#!/usr/bin/env python3
"""google-flow-cli — Call Google Flow from AI Agents or local scripts via Chrome Extension or CDP.

Uses your own already-logged-in Chrome session on your local machine (your own Google One /
Google Flow credits). Never exports cookies, never bypasses authentication or CAPTCHA, and
never communicates with any remote server outside https://flow.google.com/.

Zero third-party dependencies — pure Python 3.10+ standard library.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import json
import os
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_FLOW_URL = "https://flow.google.com/"
DEFAULT_BRIDGE_URL = os.environ.get("FLOW_BRIDGE_URL", "http://127.0.0.1:18790").rstrip("/")
DEFAULT_BRIDGE_TOKEN = os.environ.get("FLOW_BRIDGE_TOKEN", "").strip()
DEFAULT_DOWNLOADS_DIR = Path(os.environ.get("FLOW_DOWNLOADS_DIR", str(Path.home() / "Downloads"))).expanduser()

IMAGE_MODELS: dict[str, str] = {
    "nano-banana-3": "Nano Banana 3",
    "nano-banana-2.1": "Nano Banana 2.1",
    "nano-banana-pro": "Nano Banana Pro",
    "nano-banana-2-lite": "Nano Banana 2 Lite",
}

VIDEO_MODELS: dict[str, str] = {
    "omni-1.2-flash": "Omni 1.2 Flash",
    "veo-3.1-lite": "Veo 3.1 - Lite",
    "veo-3.1-fast": "Veo 3.1 - Fast",
    "veo-3.1-quality": "Veo 3.1 - Quality",
}

DEFAULT_IMAGE_MODEL = "nano-banana-2.1"
DEFAULT_IMAGE_UPSCALE = "4k"
DEFAULT_VIDEO_MODEL = "omni-1.2-flash"
DEFAULT_VIDEO_RESOLUTION = "360p"

ASPECT_RATIOS_IMAGE = ("16:9", "4:3", "1:1", "3:4", "9:16")
ASPECT_RATIOS_VIDEO = ("16:9", "9:16")


def log(msg: str) -> None:
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def discover_devtools_port_file() -> Path:
    """Locate Chrome's DevToolsActivePort file across macOS, Linux, and Windows."""
    env_override = os.environ.get("CHROME_DEVTOOLS_PORT_FILE", "").strip()
    if env_override:
        return Path(env_override).expanduser()
    home = Path.home()
    system = platform.system()
    candidates: list[Path] = []
    if system == "Darwin":
        candidates.append(home / "Library/Application Support/Google/Chrome/DevToolsActivePort")
    elif system == "Windows":
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local")))
        candidates.append(local_app / "Google/Chrome/User Data/DevToolsActivePort")
    else:
        candidates.extend(
            [
                home / ".config/google-chrome/DevToolsActivePort",
                home / ".config/chromium/DevToolsActivePort",
            ]
        )
    for c in candidates:
        if c.exists():
            return c
    return candidates[0]


def validate_image_upscale(model: str | None, resolution: str | None, upscale: str | None) -> None:
    """Catch invalid 8K upscale pairs before running a Flow job."""
    m = (model or DEFAULT_IMAGE_MODEL).strip().lower()
    res = (resolution or "").strip().lower()
    up = (upscale or DEFAULT_IMAGE_UPSCALE).strip().lower()
    if up == "8k":
        if "nano-banana-3" not in m:
            raise ValueError(
                f"Invalid combination for {model}: --upscale 8k is only supported for nano-banana-3 with native --resolution 2k."
            )
        if res and res != "2k":
            raise ValueError(
                f"Invalid combination for {model}: --upscale 8k requires native --resolution 2k (not '{res}')."
            )


def validate_video_upscale(model: str, resolution: str | None, upscale: str | None) -> None:
    """Catch invalid resolution->upscale pairs before spending Flow credits."""
    m = (model or DEFAULT_VIDEO_MODEL).strip().lower()
    res = (resolution or DEFAULT_VIDEO_RESOLUTION).strip().lower()
    up = (upscale or "original").strip().lower()

    if "omni" in m and res == "360p" and up in ("1080p", "4k"):
        raise ValueError(
            f"Invalid combination for {model}: --resolution 360p only offers '720p-upscaled' (0 credits), "
            f"not '{up}'. Use --resolution 720p to unlock 0-credit '1080p' upscale (or Ultra +50 credits '4k')."
        )


def estimate_credits(
    media_type: str,
    *,
    model: str | None = None,
    resolution: str = DEFAULT_VIDEO_RESOLUTION,
    duration: int = 8,
    count: int = 1,
    upscale: str = "original",
    ultra_tier: bool = False,
) -> dict[str, Any]:
    """Return an offline estimate of Google Flow credits based on verified 2026 UI pricing."""
    count = max(1, int(count))
    if media_type == "image":
        m = (model or DEFAULT_IMAGE_MODEL).lower()
        validate_image_upscale(m, resolution if resolution in ("1k", "2k") else None, upscale)
        if "nano-banana-3" in m:
            note = (
                "Google Flow image generations & upscales cost 0 credits (daily limits per plan): "
                "Nano Banana 3 1K = 20/150/600/day (Free/Plus&Pro/Ultra); "
                "native 2K = N/A / 75 / 300/day; 8K upscale (from native 2K) = Ultra 50/day; "
                "Image Extract = 0/30/120/day; SVG Editor = 0/15/60/day."
            )
        else:
            note = (
                "Google Flow image generations & upscales cost 0 credits (daily limits per plan): "
                "Nano Banana 2.1 & 2 Lite share 400/1,000/1,000/day (Free/Plus&Pro/Ultra); "
                "2K upscale 200/500/500/day; Ultra 4K upscale 200/day."
            )
        return {
            "mediaType": "image",
            "model": IMAGE_MODELS.get(m, model or DEFAULT_IMAGE_MODEL),
            "resolution": resolution if resolution in ("1k", "2k") else None,
            "count": count,
            "upscale": upscale,
            "generationCredits": 0,
            "upscaleCredits": 0,
            "totalCredits": 0,
            "note": note,
        }

    m = (model or DEFAULT_VIDEO_MODEL).lower()
    res = (resolution or DEFAULT_VIDEO_RESOLUTION).lower()
    up = (upscale or "original").lower()
    validate_video_upscale(m, res, up)

    dur = max(3, min(15, int(duration or 8)))
    gen_per_clip: int | None = None
    note = ""

    if "omni" in m:
        base_rate = 1 if res == "360p" else 3
        normal_secs = min(dur, 10)
        extra_secs = max(0, dur - 10)
        gen_per_clip = normal_secs * base_rate + extra_secs * (base_rate * 2)
        note = (
            "Omni 1.2 Flash: <=10s is 1 cr/s (360p) or 3 cr/s (720p); 11-15s doubles per extra sec. "
            "360p->720p and 720p->1080p upscaling cost 0 credits."
        )
    elif "veo-3.1-lite" in m:
        gen_per_clip = 5 if ultra_tier else 10
        note = "Veo 3.1 Lite: 10 credits per 8s clip (5 credits on Ultra)."
    else:
        note = "Run with --dry-run to read the exact live credit badge from Google Flow UI."

    up_per_clip = 50 if up == "4k" else 0
    gen_total = gen_per_clip * count if gen_per_clip is not None else None
    up_total = up_per_clip * count
    total = (gen_total + up_total) if gen_total is not None else None
    return {
        "mediaType": "video",
        "model": VIDEO_MODELS.get(m, model or DEFAULT_VIDEO_MODEL),
        "resolution": res,
        "duration": dur,
        "count": count,
        "upscale": up,
        "generationCredits": gen_total,
        "upscaleCredits": up_total,
        "totalCredits": total,
        "note": note,
    }


# ---------------------------------------------------------------------------
# Pure-stdlib RFC6455 Chrome DevTools Protocol client
# ---------------------------------------------------------------------------


class RawWebSocket:
    """Minimal RFC6455 client over TCP using Python stdlib only."""

    def __init__(self, host: str, port: int, path: str, timeout: float = 30.0):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed unexpectedly")
            buf += chunk
        header_end = buf.index(b"\r\n\r\n")
        status_line = buf[:header_end].split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        if "101" not in status_line:
            raise ConnectionError(f"WebSocket handshake failed: {status_line}")
        self._extra = bytearray(buf[header_end + 4 :])

    def _recv_exact(self, n: int) -> bytes:
        while len(self._extra) < n:
            chunk = self.sock.recv(max(65536, n - len(self._extra)))
            if not chunk:
                raise EOFError("WebSocket connection closed")
            self._extra.extend(chunk)
        out = bytes(self._extra[:n])
        del self._extra[:n]
        return out

    def send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self.send_frame(text.encode("utf-8"), opcode=0x1)

    def recv_text(self, timeout: float | None = None) -> str:
        old_timeout = self.sock.gettimeout()
        if timeout is not None:
            self.sock.settimeout(timeout)
        try:
            fragments: list[bytes] = []
            while True:
                b1, b2 = self._recv_exact(2)
                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F
                if length == 126:
                    length = struct.unpack("!H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._recv_exact(8))[0]
                mask_key = self._recv_exact(4) if masked else b""
                data = self._recv_exact(length) if length else b""
                if masked:
                    data = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
                if opcode == 0x8:
                    raise EOFError("WebSocket closed by remote")
                if opcode == 0x9:
                    self.send_frame(data, opcode=0xA)
                    continue
                if opcode == 0xA:
                    continue
                fragments.append(data)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")
        finally:
            if timeout is not None:
                self.sock.settimeout(old_timeout)

    def close(self) -> None:
        try:
            self.send_frame(b"", opcode=0x8)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class DirectCDPBackend:
    """Connects directly to Chrome via local DevToolsActivePort or --cdp-port."""

    name = "cdp"

    def __init__(self, port_file: Path | None = None, port: int | None = None, ws_path: str | None = None):
        if port and ws_path:
            self.port = port
            self.ws_path = ws_path
        elif port:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5) as r:
                info = json.loads(r.read().decode("utf-8"))
            ws_url = info.get("webSocketDebuggerUrl", "")
            m = re.match(r"ws://[^/]+(/.*)$", ws_url)
            if not m:
                raise RuntimeError(f"Could not parse webSocketDebuggerUrl on port {port}: {ws_url}")
            self.port = port
            self.ws_path = m.group(1)
        else:
            pf = port_file or discover_devtools_port_file()
            if not pf.exists():
                raise RuntimeError(
                    f"Chrome DevToolsActivePort not found at {pf}. "
                    "Either run python3 bridge.py + load ./extension, or launch Chrome with --remote-debugging-port=9222."
                )
            lines = [ln.strip() for ln in pf.read_text(encoding="utf-8").splitlines() if ln.strip()]
            if len(lines) < 2:
                raise RuntimeError(f"Invalid DevToolsActivePort file: {pf}")
            self.port = int(lines[0])
            self.ws_path = lines[1]

        log(f"Connecting to Chrome CDP (127.0.0.1:{self.port})...")
        self.ws = RawWebSocket("127.0.0.1", self.port, self.ws_path, timeout=60.0)
        self._next_id = 0
        self.events: list[dict[str, Any]] = []
        self.session_id: str | None = None
        self.target_id: str | None = None

    def close(self) -> None:
        self.ws.close()

    def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        self._next_id += 1
        req_id = self._next_id
        msg: dict[str, Any] = {"id": req_id, "method": method}
        if params is not None:
            msg["params"] = params
        if session_id:
            msg["sessionId"] = session_id
        self.ws.send_text(json.dumps(msg))

        deadline = time.time() + timeout
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError(f"CDP timeout waiting for {method}")
            raw = self.ws.recv_text(timeout=rem)
            data = json.loads(raw)
            if data.get("id") == req_id:
                if "error" in data:
                    raise RuntimeError(f"CDP {method} error: {data['error']}")
                return data.get("result") or {}
            if "method" in data:
                self.events.append(data)
                if len(self.events) > 200:
                    del self.events[:100]

    def drain_events(self, method_name: str | None = None) -> list[dict[str, Any]]:
        if method_name is None:
            out = list(self.events)
            self.events.clear()
            return out
        matched = [e for e in self.events if e.get("method") == method_name]
        self.events = [e for e in self.events if e.get("method") != method_name]
        return matched

    def wait_for_event(self, method_name: str, timeout: float = 15.0) -> dict[str, Any]:
        for idx, ev in enumerate(self.events):
            if ev.get("method") == method_name:
                return self.events.pop(idx)
        deadline = time.time() + timeout
        while True:
            rem = deadline - time.time()
            if rem <= 0:
                raise TimeoutError(f"Timed out waiting for CDP event {method_name}")
            raw = self.ws.recv_text(timeout=rem)
            data = json.loads(raw)
            if data.get("method") == method_name:
                return data
            if "method" in data:
                self.events.append(data)

    def attach_flow_tab(self, project_url: str | None = None) -> str:
        res = self.send("Target.getTargets")
        pages = [t for t in res.get("targetInfos", []) if t.get("type") == "page"]
        chosen = None
        if project_url:
            for t in pages:
                if project_url.rstrip("/") in (t.get("url") or ""):
                    chosen = t
                    break
        if not chosen:
            for t in pages:
                if "flow.google.com/project/" in (t.get("url") or ""):
                    chosen = t
                    break
        if not chosen:
            for t in pages:
                if "flow.google.com" in (t.get("url") or ""):
                    chosen = t
                    break
        if chosen:
            self.target_id = chosen["targetId"]
            log(f"Reusing Google Flow tab: {chosen.get('url')}")
        else:
            target_url = project_url or DEFAULT_FLOW_URL
            log(f"Opening Google Flow tab in background: {target_url}")
            created = self.send("Target.createTarget", {"url": target_url, "background": True})
            self.target_id = created["targetId"]
            time.sleep(4.0)

        attached = self.send("Target.attachToTarget", {"targetId": self.target_id, "flatten": True})
        self.session_id = attached["sessionId"]
        self.send("Page.enable", {}, session_id=self.session_id)
        self.send("Runtime.enable", {}, session_id=self.session_id)
        self.send("DOM.enable", {}, session_id=self.session_id)

        if project_url:
            cur_url = self.eval_js("location.href") or ""
            if project_url.rstrip("/") not in cur_url:
                self.send("Page.navigate", {"url": project_url}, session_id=self.session_id)
                time.sleep(3.5)
        return self.session_id

    def eval_js(self, expr: str, *, await_promise: bool = True, timeout: float = 20.0) -> Any:
        assert self.session_id
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": True,
            },
            session_id=self.session_id,
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
            raise RuntimeError(f"Page JS error: {desc[:300]}")
        return (res.get("result") or {}).get("value")

    def click_point(self, x: float, y: float) -> None:
        assert self.session_id
        for ev_type in ("mouseMoved", "mousePressed", "mouseReleased"):
            params: dict[str, Any] = {"type": ev_type, "x": x, "y": y}
            if ev_type != "mouseMoved":
                params["button"] = "left"
                params["clickCount"] = 1
            self.send("Input.dispatchMouseEvent", params, session_id=self.session_id)

    def insert_text(self, text: str) -> None:
        assert self.session_id
        self.send("Input.insertText", {"text": text}, session_id=self.session_id)

    def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0) -> None:
        assert self.session_id
        base: dict[str, Any] = {"key": key, "modifiers": modifiers}
        if code:
            base["code"] = code
        if windows_vk:
            base["windowsVirtualKeyCode"] = windows_vk
            base["nativeVirtualKeyCode"] = windows_vk
        self.send("Input.dispatchKeyEvent", {"type": "keyDown", **base}, session_id=self.session_id)
        self.send("Input.dispatchKeyEvent", {"type": "keyUp", **base}, session_id=self.session_id)

    def upload_via_file_chooser(self, trigger_click_js: str, file_paths: list[Path]) -> bool:
        assert self.session_id
        abs_files = [str(p.resolve()) for p in file_paths]
        self.drain_events("Page.fileChooserOpened")
        self.send("Page.setInterceptFileChooserDialog", {"enabled": True}, session_id=self.session_id)
        try:
            clicked = self.eval_js(trigger_click_js, await_promise=False)
            if not clicked:
                raise RuntimeError("Upload button not found or not clicked")
            ev = self.wait_for_event("Page.fileChooserOpened", timeout=10.0)
            backend_node_id = (ev.get("params") or {}).get("backendNodeId")
            if not backend_node_id:
                raise RuntimeError(f"Page.fileChooserOpened missing backendNodeId: {ev}")
            self.send(
                "DOM.setFileInputFiles",
                {"backendNodeId": backend_node_id, "files": abs_files},
                session_id=self.session_id,
            )
            return True
        finally:
            try:
                self.send("Page.setInterceptFileChooserDialog", {"enabled": False}, session_id=self.session_id)
            except Exception:
                pass


class BridgeBackend:
    """Connects to Chrome through the bundled MV3 extension + bridge.py (or compatible HTTP bridge)."""

    name = "bridge"

    def __init__(self, bridge_url: str = DEFAULT_BRIDGE_URL, token: str = DEFAULT_BRIDGE_TOKEN):
        self.bridge_url = bridge_url.rstrip("/")
        self.token = token
        self.client_id: str | None = None
        self.tab_id: int | None = None
        self.supports_upload: bool = False

    def close(self) -> None:
        pass

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.token:
            h["X-Flow-Bridge-Token"] = self.token
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def call(self, action: str, args: dict[str, Any] | None = None, *, retries: int = 5, timeout: int = 50) -> dict[str, Any]:
        payload_args = dict(args or {})
        if self.client_id and "clientId" not in payload_args:
            payload_args["clientId"] = self.client_id
        body = json.dumps({"action": action, "args": payload_args}, ensure_ascii=False).encode("utf-8")
        last_err = ""
        for attempt in range(1, retries + 1):
            req = urllib.request.Request(f"{self.bridge_url}/agent/call", data=body, headers=self._headers(), method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.loads(r.read().decode("utf-8"))
                if not data.get("ok"):
                    raise RuntimeError(f"Bridge {action} error: {data}")
                return data
            except urllib.error.HTTPError as e:
                last_err = f"HTTP {e.code}: {e.read().decode('utf-8', errors='ignore')}"
                if e.code in (502, 503, 504) and attempt < retries:
                    log(f"  [bridge retry {attempt}/{retries}] {action}: {last_err[:120]}")
                    time.sleep(2.0)
                    continue
                raise RuntimeError(last_err) from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = f"{type(e).__name__}: {e}"
                if attempt < retries:
                    log(f"  [bridge retry {attempt}/{retries}] {action}: {last_err[:120]}")
                    time.sleep(2.0)
                    continue
                raise RuntimeError(last_err) from None
        raise RuntimeError(f"Bridge {action} failed: {last_err}")

    def attach_flow_tab(self, project_url: str | None = None) -> str:
        req = urllib.request.Request(f"{self.bridge_url}/health", headers=self._headers())
        with urllib.request.urlopen(req, timeout=5) as r:
            health = json.loads(r.read().decode("utf-8"))
        session = health.get("browserSession") or {}
        clients = health.get("clients") or []
        if not clients:
            raise RuntimeError(
                f"No Chrome extension connected to {self.bridge_url}. "
                "Start python3 bridge.py and load ./extension in chrome://extensions."
            )
        upload_clients = [c for c in clients if "page.upload" in (c.get("supportedActions") or [])]
        if upload_clients:
            upload_clients.sort(key=lambda c: str(c.get("lastSeenAt") or ""), reverse=True)
            chosen_client = upload_clients[0]
            self.client_id = chosen_client["clientId"]
            self.supports_upload = True
            log(f"[bridge] Connected extension client {self.client_id} (v{chosen_client.get('extensionVersion', '?')})")
        else:
            self.client_id = session.get("recommendedRawCdpClientId") or session.get("recommendedClientId") or clients[0]["clientId"]
            chosen_client = next((c for c in clients if c.get("clientId") == self.client_id), clients[0])
            self.supports_upload = "page.upload" in (chosen_client.get("supportedActions") or [])

        tabs = self.call("tabs", {})["result"].get("tabs", [])
        chosen = None
        for t in tabs:
            u = t.get("url") or ""
            if project_url and project_url.rstrip("/") in u:
                chosen = t
                break
            if not project_url and "flow.google.com/project/" in u:
                chosen = t
                break
        if not chosen and not project_url:
            for t in tabs:
                if "flow.google.com" in (t.get("url") or ""):
                    chosen = t
                    break
        if chosen:
            self.tab_id = int(chosen["id"])
            log(f"[bridge] Reusing Flow tab tabId={self.tab_id}: {chosen.get('url')}")
        else:
            opened = self.call("open_url", {"url": project_url or DEFAULT_FLOW_URL, "newTab": True})
            self.tab_id = int(opened["result"]["tab"]["id"])
            time.sleep(4.0)
        return str(self.tab_id)

    def eval_js(self, expr: str, *, await_promise: bool = True, timeout: float = 20.0) -> Any:
        assert self.tab_id is not None
        res = self.call(
            "execute",
            {
                "action": "page.cdp",
                "args": {
                    "tabId": self.tab_id,
                    "method": "Runtime.evaluate",
                    "params": {
                        "expression": expr,
                        "awaitPromise": await_promise,
                        "returnByValue": True,
                    },
                },
                "timeoutMs": int(timeout * 1000),
            },
            timeout=int(timeout) + 5,
        )
        cdp = ((res.get("result") or {}).get("result") or {}).get("result") or {}
        if cdp.get("exceptionDetails"):
            raise RuntimeError(f"Page eval error: {cdp['exceptionDetails']}")
        return (cdp.get("result") or {}).get("value")

    def click_point(self, x: float, y: float) -> None:
        assert self.tab_id is not None
        if self.supports_upload:
            self.call("execute", {"action": "page.click", "args": {"tabId": self.tab_id, "x": float(x), "y": float(y)}})
            return
        self.eval_js(
            f"""(() => {{
  const el = document.elementFromPoint({x}, {y});
  if (el) el.click();
  return Boolean(el);
}})()"""
        )

    def insert_text(self, text: str) -> None:
        assert self.tab_id is not None
        if self.supports_upload:
            self.call("execute", {"action": "page.type", "args": {"tabId": self.tab_id, "insertText": True, "text": text}})
            return
        self.eval_js(
            f"""(() => {{
  document.execCommand('insertText', false, {json.dumps(text)});
  return true;
}})()"""
        )

    def press_key(self, key: str, code: str = "", windows_vk: int = 0, modifiers: int = 0) -> None:
        assert self.tab_id is not None
        self.call("key", {"tabId": self.tab_id, "key": key})

    def upload_via_file_chooser(self, trigger_click_js: str, file_paths: list[Path]) -> bool:
        assert self.tab_id is not None
        if not self.supports_upload:
            raise RuntimeError(
                "Connected bridge extension does not advertise page.upload. "
                "Reload ./extension in chrome://extensions or pass --backend cdp."
            )
        resolved = [str(p.resolve()) for p in file_paths]
        try:
            self.call(
                "execute",
                {
                    "action": "page.upload",
                    "args": {
                        "tabId": self.tab_id,
                        "files": resolved,
                        "triggerCode": trigger_click_js,
                        "timeoutMs": 15000,
                    },
                    "timeoutMs": 30000,
                },
                timeout=35,
                retries=2,
            )
            return True
        except Exception as err:
            if "BROWSER_DEBUGGER_OCCUPIED" in str(err):
                raise RuntimeError(
                    f"Flow tab tabId={self.tab_id} already has DevTools attached. "
                    "Close DevTools on that tab or open a fresh Flow tab and retry."
                ) from None
            raise


def _bridge_health(bridge_url: str, token: str = "") -> dict[str, Any] | None:
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Flow-Bridge-Token"] = token
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{bridge_url.rstrip('/')}/health", headers=headers)
        with urllib.request.urlopen(req, timeout=2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def connect_backend(
    backend: str,
    *,
    cdp_port: int | None,
    bridge_url: str,
    bridge_token: str = "",
) -> DirectCDPBackend | BridgeBackend:
    if backend == "cdp":
        return DirectCDPBackend(port=cdp_port)
    if backend == "bridge":
        return BridgeBackend(bridge_url=bridge_url, token=bridge_token)
    health = _bridge_health(bridge_url, token=bridge_token)
    if (health or {}).get("clients"):
        return BridgeBackend(bridge_url=bridge_url, token=bridge_token)
    log(f"Local extension bridge not online at {bridge_url}; falling back to direct Chrome CDP...")
    return DirectCDPBackend(port=cdp_port)


# ---------------------------------------------------------------------------
# Google Flow page controller
# ---------------------------------------------------------------------------


class FlowPolicyError(RuntimeError):
    """Raised when Google Flow rejects a generation with a visible Failed card or policy alert."""


class FlowController:
    def __init__(
        self,
        drv: DirectCDPBackend | BridgeBackend,
        *,
        downloads_dir: Path = DEFAULT_DOWNLOADS_DIR,
        action_delay: float = 1.5,
    ):
        self.drv = drv
        self.downloads_dir = downloads_dir
        self.action_delay = max(0.0, float(action_delay))

    def _pause(self, factor: float = 1.0) -> None:
        if self.action_delay > 0:
            time.sleep(self.action_delay * factor)

    def _click_el_center(self, selector_js: str) -> dict[str, Any]:
        info = self.drv.eval_js(
            f"""(() => {{
  const el = {selector_js};
  if (!el) return {{ ok: false }};
  el.scrollIntoView({{ block: 'center', inline: 'center' }});
  const r = el.getBoundingClientRect();
  return {{
    ok: r.width > 0 && r.height > 0,
    x: r.left + r.width / 2,
    y: r.top + r.height / 2,
    text: (el.innerText || el.getAttribute('aria-label') || '').trim().slice(0, 80),
    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
  }};
}})()"""
        )
        if not info or not info.get("ok"):
            return info or {"ok": False}
        self.drv.click_point(info["x"], info["y"])
        return info

    def check_blockers(self) -> None:
        """Stop immediately on Google Sign-In pages or visible CAPTCHA challenges (never bypass)."""
        state = self.drv.eval_js(
            """(() => {
  const url = location.href;
  const recaptchaChallenge = [...document.querySelectorAll('iframe')].some(f => {
    const src = f.src || '';
    const r = f.getBoundingClientRect();
    return /recaptcha.*bframe|captcha/i.test(src) && r.width > 120 && r.height > 120;
  });
  return { url, recaptchaChallenge, hasSignIn: /accounts\\.google\\.com/i.test(url) };
})()"""
        )
        if state.get("hasSignIn"):
            raise RuntimeError(f"Chrome is not signed into Google ({state['url']}). Please sign in manually first.")
        if state.get("recaptchaChallenge"):
            raise RuntimeError("Visible CAPTCHA challenge detected. Stopped automatically — complete it in Chrome manually.")

    def ensure_project_grid(self) -> str:
        self.check_blockers()
        url = self.drv.eval_js("location.href") or ""
        if "/edit/" in url:
            self._click_el_center('document.querySelector(\'button[aria-label*="Back button"], button[aria-label="Back"]\')')
            time.sleep(1.2)
            url = self.drv.eval_js("location.href") or ""
            if "/edit/" in url:
                proj_base = url.split("/edit/", 1)[0]
                self.drv.eval_js(f"history.back(); true;")
                time.sleep(1.5)
                url = self.drv.eval_js("location.href") or ""
                if "/edit/" in url and proj_base.startswith("https://flow.google.com/project/"):
                    self.drv.eval_js(f"location.assign({json.dumps(proj_base)}); true;")
                    time.sleep(2.5)
                    url = self.drv.eval_js("location.href") or ""
        if "/project/" not in url:
            clicked = self._click_el_center(
                """[...document.querySelectorAll('a[href*="/project/"], button')]
                  .find(el => /new project|create/i.test(el.innerText || el.getAttribute('aria-label') || '') || (el.getAttribute('href') || '').includes('/project/'))"""
            )
            if clicked.get("ok"):
                time.sleep(3.0)
                url = self.drv.eval_js("location.href") or ""
        if "/project/" not in url:
            raise RuntimeError(
                f"Not inside a Google Flow project page (current URL: {url}). "
                "Open a Flow project in Chrome or pass --project-url."
            )
        has_picker = self.drv.eval_js("Boolean(document.querySelector('[role=\"listbox\"][aria-label=\"Asset list\"], [role=\"dialog\"]'))")
        if has_picker:
            self.drv.press_key("Escape", "Escape", 27)
            time.sleep(0.3)
        self._click_el_center(
            """[...document.querySelectorAll('nav button')].find(b => /All media/i.test(b.innerText || '') && b.getBoundingClientRect().width > 0)"""
        )
        # Scroll grid and all scrollable ancestors back to top so newest tiles stay at row 1
        self.drv.eval_js(
            """(() => {
  window.scrollTo(0, 0);
  for (const el of document.querySelectorAll('*')) {
    if (el.scrollTop > 0) el.scrollTop = 0;
  }
  return true;
})()"""
        )
        time.sleep(0.25)
        return url

    def ensure_direct_composer(self) -> None:
        for _ in range(2):
            state = self.drv.eval_js(
                """(() => {
  const settingsBtn = document.querySelector('button[aria-label="Settings trigger"]');
  const agentBtn = document.querySelector('button[aria-label="Flow Agent"]');
  const closeBtn = [...document.querySelectorAll('button[aria-label="Close"]')].find(b => {
    const r = b.getBoundingClientRect();
    return r.width > 0 && r.left > window.innerWidth * 0.5;
  });
  return {
    hasSettingsTrigger: Boolean(settingsBtn && settingsBtn.getBoundingClientRect().width > 0),
    agentPressed: agentBtn ? agentBtn.getAttribute('aria-pressed') : null,
    hasSideClose: Boolean(closeBtn),
  };
})()"""
            )
            if state.get("hasSettingsTrigger") and state.get("agentPressed") != "true":
                return
            if state.get("hasSideClose") and not state.get("agentPressed"):
                self._click_el_center(
                    """[...document.querySelectorAll('button[aria-label="Close"]')].find(b => {
                      const r = b.getBoundingClientRect();
                      return r.width > 0 && r.left > window.innerWidth * 0.5;
                    })"""
                )
                time.sleep(0.5)
            elif state.get("agentPressed") == "true":
                self._click_el_center('document.querySelector(\'button[aria-label="Flow Agent"]\')')
                time.sleep(0.5)
            else:
                time.sleep(0.4)

    def read_status(self) -> dict[str, Any]:
        url = self.ensure_project_grid()
        self.ensure_direct_composer()
        self._click_el_center('document.querySelector(\'[aria-label="Account details"]\')')
        time.sleep(0.6)
        acct = self.drv.eval_js(
            """(() => {
  const text = document.body.innerText || '';
  const emailM = text.match(/[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}/);
  const creditsM = text.match(/([\\d,]+)\\s+Google Flow credits/i);
  const resetM = text.match(/Resets\\s+([^\\n]+)/i);
  const wm = document.querySelector('[role="switch"][aria-label*="watermark" i]');
  return {
    email: emailM ? emailM[0] : null,
    credits: creditsM ? creditsM[1] : null,
    resets: resetM ? resetM[1].trim() : null,
    visibleWatermarking: wm ? wm.getAttribute('aria-checked') : null,
  };
})()"""
        )
        self._click_el_center('document.querySelector(\'[aria-label="Close account panel"]\')')
        time.sleep(0.3)

        summary = self.drv.eval_js(
            """(() => {
  const settingsBtn = document.querySelector('button[aria-label="Settings trigger"]');
  const imgs = document.querySelectorAll('img[alt="Tile displaying a user\\'s image"]').length;
  const vids = document.querySelectorAll('img[alt="Generated video thumbnail"]').length;
  return {
    settingsSummary: settingsBtn ? settingsBtn.innerText.replace(/\\s+/g, ' ').trim() : '',
    imageTiles: imgs,
    videoTiles: vids,
  };
})()"""
        )
        return {"backend": self.drv.name, "projectUrl": url, **acct, **summary}

    def _is_settings_popover_open(self) -> bool:
        return bool(
            self.drv.eval_js(
                """Boolean([...document.querySelectorAll('[role="radio"]')].find(r => r.getBoundingClientRect().width > 0 && /\\b(Image|Video)\\b/i.test(r.innerText || '')))"""
            )
        )

    def open_settings_popover(self) -> None:
        if not self._is_settings_popover_open():
            self._click_el_center('document.querySelector(\'button[aria-label="Settings trigger"]\')')
            deadline = time.time() + 2.5
            while time.time() < deadline:
                if self._is_settings_popover_open():
                    break
                time.sleep(0.15)
            time.sleep(0.2)

    def close_settings_popover(self) -> None:
        if self._is_settings_popover_open():
            self._click_el_center('document.querySelector(\'button[aria-label="Settings trigger"]\')')
            time.sleep(0.3)

    def _click_radio(self, label: str) -> bool:
        info = self._click_el_center(
            f"""[...document.querySelectorAll('[role="radio"]')].find(el => {{
  const r = el.getBoundingClientRect();
  if (r.width === 0 || r.height === 0) return false;
  const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
  const aria = (el.getAttribute('aria-label') || '').trim();
  const want = {json.dumps(label)}.toLowerCase();
  return aria.toLowerCase() === want || lines.some(l => l.toLowerCase() === want);
}})"""
        )
        if not info.get("ok") or info.get("disabled"):
            return False
        time.sleep(0.25)
        return True

    def _select_model(self, model_label: str) -> str:
        cur = self.drv.eval_js(
            """(document.querySelector('button[aria-label="Select model family"]')?.innerText || '').replace(/arrow_drop_down/g, '').replace(/\\s+/g, ' ').trim()"""
        )
        if model_label.lower() in cur.lower():
            return cur
        self._click_el_center('document.querySelector(\'button[aria-label="Select model family"]\')')
        deadline = time.time() + 2.0
        while time.time() < deadline:
            has_items = self.drv.eval_js(
                """[...document.querySelectorAll('[role="menuitem"]')].some(el => el.getBoundingClientRect().width > 0)"""
            )
            if has_items:
                break
            time.sleep(0.15)
        picked = self._click_el_center(
            f"""(() => {{
  const items = [...document.querySelectorAll('[role="menuitem"]')].filter(el => el.getBoundingClientRect().width > 0);
  const want = {json.dumps(model_label)}.toLowerCase();
  const norm = s => s.replace(/🍌/g, '').replace(/Leaving\\s+\\w+\\s+\\d+/ig, '').replace(/\\s+/g, ' ').trim().toLowerCase();
  return items.find(el => norm(el.innerText || '') === want)
      || items.find(el => norm(el.innerText || '').includes(want));
}})()"""
        )
        time.sleep(0.35)
        if not picked.get("ok"):
            self.drv.press_key("Escape", "Escape", 27)
            raise RuntimeError(
                f"Model not found in dropdown: {model_label}. "
                "(Tip: Omni 1.2 Flash is listed under --video-mode ingredients.)"
            )
        return self.drv.eval_js(
            """(document.querySelector('button[aria-label="Select model family"]')?.innerText || '').replace(/arrow_drop_down/g, '').replace(/\\s+/g, ' ').trim()"""
        )

    def _set_omni_duration_slider(self, seconds: int) -> None:
        seconds = max(3, min(15, int(seconds)))
        target_val = seconds - 3
        ok = self.drv.eval_js(
            f"""(() => {{
  const inp = document.querySelector('input[type="range"]');
  if (!inp) return false;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(inp, {json.dumps(str(target_val))});
  inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
  inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
  return inp.value === {json.dumps(str(target_val))};
}})()"""
        )
        if not ok:
            for _ in range(16):
                cur = self.drv.eval_js(
                    """(() => {
  const s = document.querySelector('[role="slider"]');
  if (!s) return null;
  s.focus();
  return Number(s.getAttribute('aria-valuenow'));
})()"""
                )
                if cur is None or cur == target_val:
                    return
                if cur < target_val:
                    self.drv.press_key("ArrowRight", "ArrowRight", 39)
                else:
                    self.drv.press_key("ArrowLeft", "ArrowLeft", 37)
                time.sleep(0.08)
        else:
            time.sleep(0.25)

    def _select_aspect(self, aspect: str) -> None:
        btn_info = self.drv.eval_js(
            """(() => {
  const btn = document.querySelector('button[aria-label^="Aspect ratio:"]');
  if (!btn) return {found: false};
  const r = btn.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return {found: false};
  return {found: true, label: btn.getAttribute('aria-label') || '', x: r.left + r.width / 2, y: r.top + r.height / 2};
})()"""
        )
        if btn_info and btn_info.get("found"):
            if aspect in btn_info.get("label", ""):
                return
            self.drv.click_point(btn_info["x"], btn_info["y"])
            time.sleep(0.5)
            opt = self.drv.eval_js(
                f"""(() => {{
  const want = {json.dumps(aspect.strip())};
  const items = [...document.querySelectorAll('[role="menuitemradio"], [role="menuitem"], [role="option"]')].filter(el => el.getBoundingClientRect().width > 0);
  const hit = items.find(el => {{
    const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
    return t === want || t.startsWith(want + ' ') || t.includes(' ' + want + ' ');
  }});
  if (!hit) return {{found: false}};
  const r = hit.getBoundingClientRect();
  return {{found: true, x: r.left + r.width / 2, y: r.top + r.height / 2}};
}})()"""
            )
            if opt and opt.get("found"):
                self.drv.click_point(opt["x"], opt["y"])
                time.sleep(0.35)
                return
            self.drv.press_key("Escape", "Escape", 27)
            time.sleep(0.2)
        self._click_radio(aspect)

    def configure_settings(
        self,
        *,
        media_type: str,
        model: str | None = None,
        aspect: str | None = None,
        count: int = 1,
        thinking: str | None = None,
        video_mode: str = "ingredients",
        resolution: str | None = None,
        duration: int | None = None,
    ) -> dict[str, Any]:
        self.open_settings_popover()
        self._pause(0.8)
        self._click_radio("Image" if media_type == "image" else "Video")
        self._pause(0.8)

        if media_type == "video":
            self._click_radio("Frames" if video_mode == "frames" else "Ingredients")
            self._pause(0.8)

        if aspect:
            self._select_aspect(aspect)
            self._pause(0.8)

        if model:
            table = IMAGE_MODELS if media_type == "image" else VIDEO_MODELS
            label = table.get(model.lower(), model)
            chosen_model = self._select_model(label)
            self._pause(0.8)
        else:
            chosen_model = self.drv.eval_js(
                """(document.querySelector('button[aria-label="Select model family"]')?.innerText || '').replace(/\\s+/g, ' ').trim()"""
            )

        if media_type == "image":
            if resolution:
                self._click_radio(resolution.lower())
                self._pause(0.8)
            if thinking:
                self._click_radio(thinking.capitalize())
                self._pause(0.8)

        if media_type == "video":
            if resolution:
                self._click_radio(resolution)
                self._pause(0.8)
            if duration is not None:
                has_slider = self.drv.eval_js("Boolean(document.querySelector('input[type=\"range\"], [role=\"slider\"]'))")
                if has_slider:
                    self._set_omni_duration_slider(duration)
                else:
                    self._click_radio(f"{duration}s")
                self._pause(0.8)

        self._click_radio(f"x{max(1, min(4, int(count)))}")
        self._pause(0.8)

        cost_text = self.drv.eval_js(
            """(() => {
  const a = [...document.querySelectorAll('a')].find(x => /\\d+\\s+credits?/i.test(x.innerText || '') && x.getBoundingClientRect().width > 0);
  return a ? a.innerText.trim() : '';
})()"""
        )
        self.close_settings_popover()
        self._pause(0.6)
        summary = self.drv.eval_js(
            """(document.querySelector('button[aria-label="Settings trigger"]')?.innerText || '').replace(/\\s+/g, ' ').trim()"""
        )
        return {"model": chosen_model, "cost": cost_text, "summary": summary}

    def clear_prompt(self) -> None:
        self.close_settings_popover()
        has_clear = self._click_el_center('document.querySelector(\'button[aria-label="Clear prompt"]\')')
        if has_clear.get("ok"):
            time.sleep(0.3)
        self.drv.eval_js(
            """(() => {
  const tb = document.querySelector('div[role="textbox"][contenteditable="true"]');
  if (tb) {
    tb.focus();
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(tb);
    sel.removeAllRanges();
    sel.addRange(range);
  }
  return true;
})()"""
        )
        self.drv.press_key("Backspace", "Backspace", 8)
        time.sleep(0.15)

    def set_prompt(self, prompt: str) -> None:
        tb = self._click_el_center('document.querySelector(\'div[role="textbox"][contenteditable="true"]\')')
        if not tb.get("ok"):
            raise RuntimeError("Google Flow prompt textbox not found")
        time.sleep(0.15)
        self.drv.insert_text(prompt)
        time.sleep(0.3)

    def _try_reuse_existing_asset(self, filename: str) -> bool:
        has_search = self.drv.eval_js(
            f"""(() => {{
  const inp = document.querySelector('input[aria-label="Search assets"], input[placeholder*="Search" i]');
  if (!inp || inp.getBoundingClientRect().width === 0) return false;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(inp, {json.dumps(filename)});
  inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
  return true;
}})()"""
        )
        if has_search:
            time.sleep(0.45)

        matched = self._click_el_center(
            f"""(() => {{
  const lb = document.querySelector('[role="listbox"][aria-label="Asset list"]');
  if (!lb) return null;
  const want = {json.dumps(filename)}.toLowerCase();
  return [...lb.querySelectorAll('[role="option"]')].find(o => {{
    const txt = (o.innerText || o.getAttribute('aria-label') || '').trim().toLowerCase();
    const firstLine = txt.split('\\n')[0].trim();
    return firstLine === want || txt === want || txt.startsWith(want + ' ');
  }}) || null;
}})()"""
        )
        if matched.get("ok"):
            time.sleep(0.35)
            self._click_el_center(
                """[...document.querySelectorAll('button')].find(b => /^add to prompt$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().width > 0)"""
            )
            time.sleep(0.4)
            return True

        if has_search:
            self.drv.eval_js(
                """(() => {
  const inp = document.querySelector('input[aria-label="Search assets"], input[placeholder*="Search" i]');
  if (!inp) return false;
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
  setter.call(inp, '');
  inp.dispatchEvent(new Event('input', { bubbles: true }));
  return true;
})()"""
            )
            time.sleep(0.3)
        return False

    def attach_local_images(self, paths: list[Path], *, slot_button: str = "ingredients") -> None:
        for p in paths:
            if not p.exists():
                raise FileNotFoundError(f"Reference image not found: {p}")

        for p in paths:
            if slot_button == "start":
                btn_js = """[...document.querySelectorAll('button')].find(b => (b.innerText || '').trim() === 'Start' && b.getBoundingClientRect().width > 0)"""
            elif slot_button == "end":
                btn_js = """[...document.querySelectorAll('button')].find(b => (b.innerText || '').trim() === 'End' && b.getBoundingClientRect().width > 0)"""
            else:
                btn_js = 'document.querySelector(\'button[aria-label="Add ingredients to the prompt box"]\')'

            opened = self._click_el_center(btn_js)
            if not opened.get("ok"):
                raise RuntimeError(f"Add reference button not found ({slot_button})")
            time.sleep(0.5)

            if self._try_reuse_existing_asset(p.name):
                log(f"Reused existing project asset ({slot_button}): {p.name}")
                continue

            before_opts = self.drv.eval_js(
                """[...document.querySelectorAll('[role="listbox"] [role="option"]')].map(o => (o.innerText || '').trim())"""
            ) or []
            before_count = len(before_opts)

            log(f"Uploading reference image ({slot_button}): {p.name}")
            upload_btn_js = """(() => {
  const b = [...document.querySelectorAll('button')].find(x => /upload media/i.test(x.innerText || x.getAttribute('aria-label') || '') && x.getBoundingClientRect().width > 0);
  if (!b) return false;
  b.click();
  return true;
})()"""
            self.drv.upload_via_file_chooser(upload_btn_js, [p])

            time.sleep(1.0)
            agreed = self._click_el_center(
                """[...document.querySelectorAll('[role="dialog"] button')].find(b => /^i agree$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().width > 0)"""
            )
            if agreed.get("ok"):
                time.sleep(0.8)
                self.drv.upload_via_file_chooser(upload_btn_js, [p])
                time.sleep(1.0)

            time.sleep(0.8)
            before_first = before_opts[0] if before_opts else ""
            deadline = time.time() + 40.0
            attached = False
            while time.time() < deadline:
                st = self.drv.eval_js(
                    """(() => {
  const lb = document.querySelector('[role="listbox"][aria-label="Asset list"]');
  const opts = lb ? [...lb.querySelectorAll('[role="option"]')].map(o => (o.innerText || '').trim()) : [];
  const uploading = /uploading|processing/i.test(document.body.innerText || '');
  return {
    pickerOpen: Boolean(lb && lb.getBoundingClientRect().width > 0),
    optCount: opts.length,
    firstOpt: opts[0] || '',
    uploading,
  };
})()"""
                )
                if not st["pickerOpen"]:
                    attached = True
                    break
                if (st["optCount"] > before_count or (st["firstOpt"] and st["firstOpt"] != before_first)) and not st["uploading"]:
                    time.sleep(0.6)
                    self._click_el_center('document.querySelector(\'[role="listbox"][aria-label="Asset list"] [role="option"]\')')
                    time.sleep(0.5)
                    self._click_el_center(
                        """[...document.querySelectorAll('button')].find(b => /^add to prompt$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().width > 0)"""
                    )
                    time.sleep(0.4)
                    attached = True
                    break
                time.sleep(0.8)

            if not attached:
                self.drv.press_key("Escape", "Escape", 27)
                raise RuntimeError(f"Timed out uploading reference image: {p} (tip: resize refs under 2MB JPEG)")

    def snapshot_tiles(self) -> dict[str, Any]:
        return self.drv.eval_js(
            """(() => {
  const byPos = (a, b) => {
    const ra = a.getBoundingClientRect();
    const rb = b.getBoundingClientRect();
    if (Math.abs(ra.top - rb.top) > 16) return ra.top - rb.top;
    return ra.left - rb.left;
  };
  const imgs = [...document.querySelectorAll('img[alt="Tile displaying a user\\'s image"]')]
    .filter(i => i.src && i.getBoundingClientRect().width > 40)
    .sort(byPos)
    .map(i => i.src);
  const vids = [...document.querySelectorAll('img[alt="Generated video thumbnail"]')]
    .filter(i => i.src && i.getBoundingClientRect().width > 40)
    .sort(byPos)
    .map(i => i.src);
  const failedRetry = [...document.querySelectorAll('button')].filter(b => (b.innerText || '').trim() === 'Retry' && b.getBoundingClientRect().width > 0).length;
  const failedLabel = [...document.querySelectorAll('*')].filter(e => e.children.length === 0 && /^Failed$/i.test((e.innerText || '').trim()) && e.getBoundingClientRect().width > 0).length;
  const failedCards = Math.max(failedRetry, failedLabel);
  return { images: imgs, videos: vids, failedCards };
})()"""
        )

    def start_generation(self) -> None:
        res = self._click_el_center('document.querySelector(\'button[aria-label="Start generation"]\')')
        if not res.get("ok") or res.get("disabled"):
            raise RuntimeError(f"'Start generation' button is not clickable ({res}). Check prompt/reference state.")

    def wait_for_new_tiles(
        self,
        media_type: str,
        before_srcs: list[str],
        expected_count: int,
        timeout: int,
        *,
        before_failed: int = 0,
    ) -> list[str]:
        before_set = set(before_srcs)
        key = "images" if media_type == "image" else "videos"
        t0 = time.time()
        last_log = 0.0
        time.sleep(2.5)
        while time.time() - t0 < timeout:
            self.check_blockers()
            cur = self.snapshot_tiles()
            head_window = cur[key][: max(expected_count + 2, 4)]
            new_srcs = [s for s in head_window if s not in before_set]
            if int(cur.get("failedCards", 0)) > before_failed:
                reason = self.drv.eval_js(
                    """(() => {
  const retry = [...document.querySelectorAll('button')].find(b => (b.innerText || '').trim() === 'Retry' && b.getBoundingClientRect().width > 0);
  const fLeaf = [...document.querySelectorAll('*')].find(e => e.children.length === 0 && /^Failed$/i.test((e.innerText || '').trim()) && e.getBoundingClientRect().width > 0);
  const anchor = retry || fLeaf;
  if (!anchor) return 'Generation failed';
  let p = anchor.parentElement;
  for (let i = 0; i < 4 && p; i++) {
    const t = (p.innerText || '').trim();
    if (/failed|violat|policy|unable|couldn't|unusual activity/i.test(t)) return t.replace(/\\s+/g, ' ').slice(0, 260);
    p = p.parentElement;
  }
  return 'Generation failed';
})()"""
                )
                raise FlowPolicyError(f"Google Flow generation rejected/failed: {reason}")
            pct = self.drv.eval_js(
                """(() => {
  let pct = '';
  for (const el of document.querySelectorAll('span, div, p')) {
    if (el.childElementCount > 0) continue;
    const t = (el.textContent || '').trim();
    if (/^\\d{1,2}%$/.test(t) && el.getBoundingClientRect().width > 0) { pct = t; break; }
  }
  const err = [...document.querySelectorAll('[role="alert"]')].map(e => (e.innerText || '').trim()).filter(Boolean).join(' | ');
  return { pct, alert: err };
})()"""
            )
            if pct.get("alert") and re.search(r"failed|error|violat|policy|unable|couldn't|limit|credits", pct["alert"], re.I):
                raise FlowPolicyError(f"Google Flow alert: {pct['alert']}")
            if len(new_srcs) >= expected_count and (media_type == "image" or not pct.get("pct")):
                return new_srcs[:expected_count]
            now = time.time()
            if now - last_log >= 5.0:
                last_log = now
                prog = f" ({pct['pct']})" if pct.get("pct") else ""
                log(f"  Generating... {int(now - t0)}s | ready {len(new_srcs)}/{expected_count}{prog}")
            time.sleep(2.0)
        raise TimeoutError(f"Timed out waiting for {media_type} generation ({timeout}s)")

    def _wait_for_browser_download(
        self,
        before_files: set[Path],
        before_cr: set[Path],
        exts: set[str],
        *,
        label: str,
        timeout: float = 180.0,
    ) -> Path:
        log(f"Waiting for browser download ({label}) in {self.downloads_dir}...")
        deadline = time.time() + timeout
        while time.time() < deadline:
            new_cr = set(self.downloads_dir.glob("*.crdownload")) - before_cr
            now_files = {
                p for p in self.downloads_dir.iterdir() if p.is_file() and p.suffix.lower() in exts
            } - before_files
            if now_files and not new_cr:
                cand = max(now_files, key=lambda p: p.stat().st_mtime)
                s1 = cand.stat().st_size
                if s1 > 10_000:
                    time.sleep(0.5)
                    if cand.exists() and cand.stat().st_size == s1:
                        return cand
            time.sleep(1.0)
        raise TimeoutError(f"Timed out waiting for {label} download in {self.downloads_dir}")

    def _open_detail_download_menu(self) -> list[str]:
        for _ in range(3):
            menu_labels = self.drv.eval_js(
                """(() => {
  const items = [...document.querySelectorAll('[role="menuitem"], [role="option"], [data-radix-collection-item]')].filter(el => el.getBoundingClientRect().width > 0);
  return items.map(el => (el.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean);
})()"""
            ) or []
            if any(("original" in x.lower() or "upscaled" in x.lower()) for x in menu_labels):
                return menu_labels
            self.drv.eval_js(
                """(() => {
  const btn = document.querySelector('button[aria-label="Download media"], button[aria-label*="Download"]')
    || [...document.querySelectorAll('button')].find(b => {
      const r = b.getBoundingClientRect();
      const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
      return r.width > 0 && r.top < 160 && t.includes('download');
    });
  if (btn) btn.click();
  return Boolean(btn);
})()"""
            )
            time.sleep(0.8)
        return []

    def _click_download_menu_item(self, want_text: str) -> None:
        labels = self._open_detail_download_menu()
        item = self.drv.eval_js(
            f"""(() => {{
  const items = [...document.querySelectorAll('[role="menuitem"], [role="option"], [data-radix-collection-item]')].filter(el => el.getBoundingClientRect().width > 0);
  const norm = el => (el.innerText || '').replace(/\\s+/g, ' ').trim();
  const hit = items.find(el => norm(el).toLowerCase().includes({json.dumps(want_text.lower())}));
  if (!hit) return {{ ok: false, labels: items.map(norm) }};
  const r = hit.getBoundingClientRect();
  return {{ ok: true, x: r.left + r.width / 2, y: r.top + r.height / 2, text: norm(hit) }};
}})()"""
        )
        if not item or not item.get("ok"):
            raise RuntimeError(
                f"Download menu item '{want_text}' not found (available: {item.get('labels') if item else labels})"
            )
        self.drv.click_point(item["x"], item["y"])

    def download_image_tile(self, tile_src: str, dest: Path, *, upscale: str = DEFAULT_IMAGE_UPSCALE) -> Path:
        clicked = self._click_el_center(
            f"""[...document.querySelectorAll('img')].find(x => x.src === {json.dumps(tile_src)})"""
        )
        if not clicked.get("ok"):
            raise RuntimeError("Generated image tile not found")

        deadline = time.time() + 30.0
        while time.time() < deadline:
            ready = self.drv.eval_js(
                """(() => {
  if (!location.href.includes('/edit/')) return false;
  const btn = document.querySelector('button[aria-label="Download media"], button[aria-label*="Download"]')
    || [...document.querySelectorAll('button')].find(b => {
      const r = b.getBoundingClientRect();
      const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).toLowerCase();
      return r.width > 0 && r.top < 160 && t.includes('download');
    });
  return Boolean(btn);
})()"""
            )
            if ready:
                break
            time.sleep(0.5)

        dest.parent.mkdir(parents=True, exist_ok=True)
        want_text = {
            "8k": "8K Upscaled",
            "4k": "4K Upscaled",
            "2k": "2K Upscaled",
            "1k": "1K Original size",
            "original": "Original size",
        }.get((upscale or DEFAULT_IMAGE_UPSCALE).lower(), "4K Upscaled")

        img_exts = {".jpg", ".jpeg", ".png", ".webp"}
        before_files = {p for p in self.downloads_dir.iterdir() if p.is_file() and p.suffix.lower() in img_exts}
        before_cr = set(self.downloads_dir.glob("*.crdownload"))

        try:
            self._click_download_menu_item(want_text)
            saved_dl = self._wait_for_browser_download(
                before_files, before_cr, img_exts, label=want_text, timeout=120.0
            )
            shutil.move(str(saved_dl), str(dest))
            log(f"Saved image ({want_text}): {dest} ({dest.stat().st_size / 1024:.1f} KB)")
            return dest
        finally:
            self.drv.eval_js(
                """(() => {
  const b = document.querySelector('button[aria-label*="Back button"], button[aria-label="Back"]');
  if (b) b.click();
  return Boolean(b);
})()"""
            )
            time.sleep(1.2)

    def download_image_url(self, tile_src: str, dest: Path) -> Path:
        raw_url = re.sub(r"=s\d+(-rw)?$", "=s0", tile_src)
        meta = self.drv.eval_js(
            f"""(async () => {{
  let r = await fetch({json.dumps(raw_url)}, {{ credentials: 'include' }});
  if (!r.ok) r = await fetch({json.dumps(tile_src)}, {{ credentials: 'include' }});
  if (!r.ok) return {{ ok: false, status: r.status }};
  const blob = await r.blob();
  const buf = await blob.arrayBuffer();
  const bytes = new Uint8Array(buf);
  let bin = '';
  for (let i = 0; i < bytes.length; i += 0x8000) {{
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }}
  const b64 = btoa(bin);
  window.__gfDlB64 = b64;
  return {{ ok: true, mime: blob.type, size: bytes.length, b64Len: b64.length }};
}})()""",
            timeout=60.0,
        )
        if not meta or not meta.get("ok"):
            raise RuntimeError(f"Failed to download image: {meta}")
        parts: list[str] = []
        for off in range(0, int(meta["b64Len"]), 48_000):
            chunk = self.drv.eval_js(f"(window.__gfDlB64 || '').slice({off}, {off + 48_000})", await_promise=False, timeout=20.0)
            if not isinstance(chunk, str):
                raise RuntimeError(f"Chunked image read failed at offset={off}")
            parts.append(chunk)
        self.drv.eval_js("delete window.__gfDlB64; true;", await_promise=False, timeout=10.0)
        raw = base64.b64decode("".join(parts))
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        log(f"Saved image (chunked): {dest} ({len(raw) / 1024:.1f} KB, {meta.get('mime')})")
        return dest

    def _cdp_click_xy(self, x: float, y: float) -> None:
        if isinstance(self.drv, BridgeBackend) and self.drv.tab_id is not None:
            for ev in ("mouseMoved", "mousePressed", "mouseReleased"):
                params: dict[str, Any] = {"type": ev, "x": float(x), "y": float(y)}
                if ev != "mouseMoved":
                    params.update({"button": "left", "clickCount": 1})
                self.drv.call(
                    "execute",
                    {"action": "page.cdp", "args": {"tabId": self.drv.tab_id, "method": "Input.dispatchMouseEvent", "params": params}},
                    retries=2,
                    timeout=15,
                )
                time.sleep(0.1)
        else:
            self.drv.click_point(float(x), float(y))

    def _download_extract_collection(self, out_dir: Path, *, max_layers: int = 8) -> list[str]:
        out_dir.mkdir(parents=True, exist_ok=True)
        self._click_el_center(
            """[...document.querySelectorAll('button, a')].find(b => /^Image Extract$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().left < 260 && b.getBoundingClientRect().width > 0)"""
        )
        time.sleep(2.2)
        snap = self.snapshot_tiles()
        imgs = (snap.get("images") or [])[:max_layers]
        if not imgs:
            raise RuntimeError("No extracted layer images found in Library -> Image Extract collection.")
        saved: list[str] = []
        for idx, src in enumerate(imgs, 1):
            dest = out_dir / f"layer_{idx:02d}.png"
            self.download_image_url(src, dest)
            saved.append(str(dest))
        return saved

    def extract_image_layers(
        self,
        *,
        asset_query: str | None = None,
        out_dir: Path,
        wait_sec: int = 55,
        download_only: bool = False,
    ) -> dict[str, Any]:
        """Run Nano Banana 3 Image Extract to decompose an image into transparent RGBA PNG layers."""
        self.ensure_project_grid()
        if download_only:
            files = self._download_extract_collection(out_dir)
            return {"ok": True, "mode": "download_only", "layerCount": len(files), "outputs": files}
        self._click_el_center(
            """[...document.querySelectorAll('button, a')].find(b => /\\bTools\\b/.test(b.innerText || '') && b.getBoundingClientRect().width > 0)"""
        )
        time.sleep(2.2)
        self._click_el_center(
            """[...document.querySelectorAll('button, a, [role="tab"]')].find(b => /^Templates$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().width > 0)"""
        )
        time.sleep(2.2)
        opened = self._click_el_center(
            """[...document.querySelectorAll('button, a')].find(b => /Try Image Extract|^Image Extract$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().left > 240 && b.getBoundingClientRect().width > 0)"""
        )
        if not opened.get("ok"):
            raise RuntimeError("Image Extract tool not found under Flow Tools -> Templates.")
        time.sleep(3.5)
        vp = self.drv.eval_js("({w: window.innerWidth, h: window.innerHeight})") or {"w": 1712, "h": 879}
        self._cdp_click_xy(round(vp["w"] * 0.565), round(vp["h"] * 0.550))
        time.sleep(2.2)
        if asset_query:
            picked = self._click_el_center(
                f"""[...document.querySelectorAll('[role="option"], button, li')].find(e => (e.innerText || '').toLowerCase().includes({json.dumps(asset_query.lower())}) && e.getBoundingClientRect().width > 0)"""
            )
            if not picked.get("ok"):
                raise RuntimeError(f"Asset matching '{asset_query}' not found in Flow picker.")
            self._pause(1.0)
        added = self._click_el_center(
            """[...document.querySelectorAll('button')].find(b => /^Add media$/i.test((b.innerText || '').trim()) && b.getBoundingClientRect().width > 0)"""
        )
        if not added.get("ok"):
            raise RuntimeError("'Add media' button not found in Flow asset picker.")
        log(f"Submitted Nano Banana 3 Image Extract; waiting {wait_sec}s for transparent layer split...")
        time.sleep(max(15, int(wait_sec)))
        files = self._download_extract_collection(out_dir)
        return {"ok": True, "assetQuery": asset_query or "(latest)", "layerCount": len(files), "outputs": files}

    def download_video_tile(self, thumb_src: str, dest: Path, *, upscale: str = "original") -> Path:
        self.drv.eval_js("performance.clearResourceTimings(); true;")
        clicked = self._click_el_center(
            f"""[...document.querySelectorAll('img[alt="Generated video thumbnail"]')].find(i => i.src === {json.dumps(thumb_src)})"""
        )
        if not clicked.get("ok"):
            raise RuntimeError("Generated video thumbnail tile not found")

        direct_cdn = upscale.lower() in ("original", "360p", "720p")
        deadline = time.time() + 45.0
        cdn_url = ""
        while time.time() < deadline:
            st = self.drv.eval_js(
                """(() => {
  const entries = performance.getEntriesByType('resource').filter(e => /flow-content\\.google\\/video\\//i.test(e.name));
  const vid = entries.length ? entries[entries.length - 1] : null;
  const dlBtn = document.querySelector('button[aria-label="Download media"]');
  return {
    url: location.href,
    cdnUrl: vid ? vid.name : '',
    hasDownloadBtn: Boolean(dlBtn && dlBtn.getBoundingClientRect().width > 0),
  };
})()"""
            )
            if st.get("cdnUrl") and "/edit/" in (st.get("url") or ""):
                cdn_url = st["cdnUrl"]
                if direct_cdn:
                    break
            if not direct_cdn and "/edit/" in (st.get("url") or "") and st.get("hasDownloadBtn"):
                break
            time.sleep(1.0)

        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            if direct_cdn and cdn_url:
                req = urllib.request.Request(cdn_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=90) as r:
                    data = r.read()
                dest.write_bytes(data)
                log(f"Saved video ({upscale} direct CDN): {dest} ({len(data) / (1024 * 1024):.2f} MB)")
                return dest

            before_files = set(self.downloads_dir.glob("*.mp4"))
            before_cr = set(self.downloads_dir.glob("*.crdownload"))
            want_text = {
                "original": "Original",
                "360p": "360p Original",
                "720p": "720p Original",
                "720p-upscaled": "720p Upscaled",
                "1080p": "1080p Upscaled",
                "4k": "4K Upscaled",
            }.get(upscale.lower(), "Original")
            self._click_download_menu_item(want_text)
            saved_dl = self._wait_for_browser_download(
                before_files, before_cr, {".mp4"}, label=want_text, timeout=180.0
            )
            shutil.move(str(saved_dl), str(dest))
            log(f"Saved video ({want_text}): {dest} ({dest.stat().st_size / (1024 * 1024):.2f} MB)")
            return dest
        finally:
            self._click_el_center('document.querySelector(\'button[aria-label*="Back button"], button[aria-label="Back"]\')')
            time.sleep(1.2)


def resolve_output_paths(out: Path | None, out_dir: Path | None, prefix: str, ext: str, count: int) -> list[Path]:
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if out:
        if count == 1:
            return [out]
        return [out.with_name(f"{out.stem}_{i}{out.suffix or ext}") for i in range(1, count + 1)]
    base_dir = out_dir or (Path.cwd() / "out")
    if count == 1:
        return [base_dir / f"{prefix}_{ts}{ext}"]
    return [base_dir / f"{prefix}_{ts}_{i}{ext}" for i in range(1, count + 1)]


def run_single_job(flow: FlowController, job: dict[str, Any], *, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
    media_type = str(job["type"]).strip().lower()
    if media_type not in ("image", "video"):
        raise ValueError(f"Unsupported job type: {media_type}")
    prompt = str(job["prompt"]).strip()
    if not prompt:
        raise ValueError("prompt cannot be empty")
    count = int(job.get("count", 1))
    ext = ".jpg" if media_type == "image" else ".mp4"
    out_path = Path(job["out"]).expanduser() if job.get("out") else None
    out_dir = Path(job["out_dir"]).expanduser() if job.get("out_dir") else None
    prefix = str(job.get("id") or f"flow_{media_type}")
    targets = resolve_output_paths(out_path, out_dir, prefix, ext, count)

    model = job.get("model") or (DEFAULT_IMAGE_MODEL if media_type == "image" else DEFAULT_VIDEO_MODEL)
    resolution = job.get("resolution") or (DEFAULT_VIDEO_RESOLUTION if media_type == "video" else None)
    upscale = str(job.get("upscale") or (DEFAULT_IMAGE_UPSCALE if media_type == "image" else "original"))
    if media_type == "video":
        validate_video_upscale(model, resolution, upscale)
    else:
        validate_image_upscale(model, resolution, upscale)

    if not dry_run and not force and all(t.exists() and t.stat().st_size > 1024 for t in targets):
        log(f"Skipping existing output(s): {', '.join(str(t) for t in targets)} (use --force to overwrite)")
        return {"skipped": True, "outputs": [str(t) for t in targets]}

    flow.ensure_project_grid()
    flow.ensure_direct_composer()
    flow.clear_prompt()

    cfg = flow.configure_settings(
        media_type=media_type,
        model=model,
        aspect=job.get("aspect"),
        count=count,
        thinking=job.get("thinking"),
        video_mode=job.get("video_mode", "ingredients"),
        resolution=resolution,
        duration=job.get("duration"),
    )
    log(f"Configured: {cfg['summary']} | model={cfg['model']} | live cost={cfg['cost'] or 'n/a'}")

    refs = [Path(r).expanduser() for r in (job.get("ref") or [])]
    if media_type == "video" and job.get("video_mode") == "frames":
        if job.get("start_frame"):
            flow.attach_local_images([Path(job["start_frame"]).expanduser()], slot_button="start")
        if job.get("end_frame"):
            flow.attach_local_images([Path(job["end_frame"]).expanduser()], slot_button="end")
    elif refs:
        flow.attach_local_images(refs, slot_button="ingredients")

    flow.set_prompt(prompt)

    if dry_run:
        log("[dry-run] Parameters and prompt filled; generation not started.")
        return {"dryRun": True, "config": cfg, "plannedOutputs": [str(t) for t in targets]}

    before = flow.snapshot_tiles()
    before_list = before["images"] if media_type == "image" else before["videos"]
    before_failed = int(before.get("failedCards", 0))
    flow.start_generation()
    log(f"Submitted {media_type} job (expecting {count} output(s))...")

    timeout = int(job.get("timeout") or (120 if media_type == "image" else 300))
    new_srcs = flow.wait_for_new_tiles(
        media_type,
        before_list,
        expected_count=count,
        timeout=timeout,
        before_failed=before_failed,
    )

    saved: list[str] = []
    for src, dest in zip(new_srcs, targets):
        if media_type == "image":
            flow.download_image_tile(src, dest, upscale=upscale)
        else:
            flow.download_video_tile(src, dest, upscale=upscale)
        saved.append(str(dest))

    return {"ok": True, "type": media_type, "config": cfg, "outputs": saved}


def load_manifest(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw.startswith("["):
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError("JSON manifest must be an array of job objects")
        return data
    if raw.startswith("{") and "\n" not in raw:
        return [json.loads(raw)]
    return [json.loads(line) for line in raw.splitlines() if line.strip() and not line.strip().startswith("#")]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output structured JSON")

    p = argparse.ArgumentParser(
        prog="flow_cli.py",
        description="Call Google Flow from AI Agents or local scripts via Chrome Extension bridge or direct CDP.",
        parents=[common],
    )
    p.add_argument(
        "--backend",
        choices=("auto", "bridge", "cdp"),
        default="auto",
        help="Connection mode: auto (prefer local Chrome extension bridge), bridge, or direct Chrome cdp",
    )
    p.add_argument("--bridge-url", default=DEFAULT_BRIDGE_URL, help=f"Local bridge URL (default: {DEFAULT_BRIDGE_URL})")
    p.add_argument("--bridge-token", default=DEFAULT_BRIDGE_TOKEN, help="Optional bridge token (or FLOW_BRIDGE_TOKEN)")
    p.add_argument("--cdp-port", type=int, default=None, help="Explicit Chrome remote debugging port for --backend cdp")
    p.add_argument("--project-url", default=None, help="Specific https://flow.google.com/project/... URL to target")
    p.add_argument("--downloads-dir", default=str(DEFAULT_DOWNLOADS_DIR), help=f"Chrome Downloads folder (default: {DEFAULT_DOWNLOADS_DIR})")
    p.add_argument("--action-delay", type=float, default=1.5, help="Calm UI settling delay in seconds between Flow settings actions (default: 1.5)")

    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", parents=[common], help="Inspect connected backend, Flow credit balance, and tile counts (0 credits)")

    pe = sub.add_parser("estimate", parents=[common], help="Estimate Flow credit cost offline (0 browser calls)")
    pe.add_argument("--type", dest="media_type", choices=("image", "video"), required=True)
    pe.add_argument("--model", default=None)
    pe.add_argument("--resolution", default=DEFAULT_VIDEO_RESOLUTION, choices=("1k", "2k", "360p", "720p"))
    pe.add_argument("--duration", type=int, default=8)
    pe.add_argument("--count", type=int, default=1)
    pe.add_argument("--upscale", default="original")
    pe.add_argument("--ultra", action="store_true", help="Apply Ultra tier credit rules (0-credit images / 5-credit Veo Lite)")

    pi = sub.add_parser("image", parents=[common], help="Generate image(s) via Nano Banana 3 / 2.1 / 2 Lite (0 credits)")
    pi.add_argument("--prompt", required=True)
    pi.add_argument("--model", default=DEFAULT_IMAGE_MODEL, choices=tuple(IMAGE_MODELS.keys()))
    pi.add_argument("--aspect", default="16:9", choices=ASPECT_RATIOS_IMAGE)
    pi.add_argument("--resolution", default=None, choices=("1k", "2k"), help="Native image resolution (Nano Banana 3 supports native 1k / 2k)")
    pi.add_argument("--thinking", default=None, choices=("low", "medium", "high"))
    pi.add_argument("--count", type=int, default=1, choices=(1, 2, 3, 4))
    pi.add_argument("--ref", action="append", default=[], help="Local reference image path (repeatable)")
    pi.add_argument("--upscale", default=DEFAULT_IMAGE_UPSCALE, choices=("8k", "4k", "2k", "1k", "original"), help="8k requires nano-banana-3 with native 2k (Ultra 50/day, 0 credits)")
    pi.add_argument("--out", default=None)
    pi.add_argument("--out-dir", default=None)
    pi.add_argument("--timeout", type=int, default=120)
    pi.add_argument("--dry-run", action="store_true", help="Fill prompt & settings to inspect cost without generating")
    pi.add_argument("--force", action="store_true", help="Regenerate even if output file already exists")

    px = sub.add_parser("extract", parents=[common], help="Split a Flow image into transparent RGBA PNG layers via Nano Banana 3 Image Extract (0 credits)")
    px.add_argument("--asset", default=None, help="Substring of existing asset name in the Flow project (defaults to newest)")
    px.add_argument("--out-dir", required=True, help="Directory to save extracted transparent PNG layers")
    px.add_argument("--wait", type=int, default=55, help="Seconds to wait for layer decomposition (default: 55)")
    px.add_argument("--download-only", action="store_true", help="Skip extraction and download the latest Library -> Image Extract collection")

    pv = sub.add_parser("video", parents=[common], help="Generate video(s) via Omni 1.2 Flash or Veo 3.1")
    pv.add_argument("--prompt", required=True)
    pv.add_argument("--model", default=DEFAULT_VIDEO_MODEL, help="Default: omni-1.2-flash (also supports veo-3.1-lite/fast/quality)")
    pv.add_argument("--video-mode", default="ingredients", choices=("ingredients", "frames"))
    pv.add_argument("--aspect", default="16:9", choices=ASPECT_RATIOS_VIDEO)
    pv.add_argument("--duration", type=int, default=8, help="Seconds (Omni: 3..15s; 11..15s costs 2x/extra sec)")
    pv.add_argument("--resolution", default=DEFAULT_VIDEO_RESOLUTION, choices=("360p", "720p"))
    pv.add_argument("--count", type=int, default=1, choices=(1, 2, 3, 4))
    pv.add_argument("--ref", action="append", default=[], help="Reference image path (ingredients mode)")
    pv.add_argument("--start-frame", default=None, help="Start frame path (frames mode)")
    pv.add_argument("--end-frame", default=None, help="End frame path (frames mode)")
    pv.add_argument(
        "--upscale",
        default="original",
        choices=("original", "360p", "720p", "720p-upscaled", "1080p", "4k"),
        help="360p supports 720p-upscaled (0 cr); 720p supports 1080p (0 cr) and Ultra 4k (+50 cr)",
    )
    pv.add_argument("--out", default=None)
    pv.add_argument("--out-dir", default=None)
    pv.add_argument("--timeout", type=int, default=300)
    pv.add_argument("--dry-run", action="store_true")
    pv.add_argument("--force", action="store_true")

    pb = sub.add_parser("batch", parents=[common], help="Run a JSON/JSONL manifest of image/video jobs (resume-safe)")
    pb.add_argument("--manifest", required=True)
    pb.add_argument("--out-dir", default=None)
    pb.add_argument("--report", default=None, help="Write per-job status JSON incrementally")
    pb.add_argument("--dry-run", action="store_true")
    pb.add_argument("--force", action="store_true")
    pb.add_argument("--job-interval", type=float, default=20.0, help="Cooldown seconds between executed batch jobs (default: 20)")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    if args.cmd == "estimate":
        est = estimate_credits(
            args.media_type,
            model=args.model,
            resolution=args.resolution,
            duration=args.duration,
            count=args.count,
            upscale=args.upscale,
            ultra_tier=args.ultra,
        )
        print(json.dumps(est, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "video":
        validate_video_upscale(args.model, args.resolution, args.upscale)
    if args.cmd == "image":
        validate_image_upscale(args.model, args.resolution, args.upscale)

    drv = connect_backend(
        args.backend,
        cdp_port=args.cdp_port,
        bridge_url=args.bridge_url,
        bridge_token=args.bridge_token,
    )
    try:
        drv.attach_flow_tab(project_url=args.project_url)
        flow = FlowController(drv, downloads_dir=Path(args.downloads_dir).expanduser(), action_delay=args.action_delay)

        if args.cmd == "status":
            res = flow.read_status()
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"Backend:  {res['backend']}\n"
                    f"Project:  {res['projectUrl']}\n"
                    f"Account:  {res['email']}\n"
                    f"Credits:  {res['credits']} Google Flow credits (Resets: {res['resets']})\n"
                    f"Settings: {res['settingsSummary']}\n"
                    f"Assets:   {res['imageTiles']} images | {res['videoTiles']} videos"
                )
            return 0

        if args.cmd == "extract":
            res = flow.extract_image_layers(
                asset_query=args.asset,
                out_dir=Path(args.out_dir).expanduser(),
                wait_sec=args.wait,
                download_only=args.download_only,
            )
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "image":
            res = run_single_job(
                flow,
                {
                    "type": "image",
                    "prompt": args.prompt,
                    "model": args.model,
                    "aspect": args.aspect,
                    "resolution": args.resolution,
                    "thinking": args.thinking,
                    "count": args.count,
                    "ref": args.ref,
                    "upscale": args.upscale,
                    "out": args.out,
                    "out_dir": args.out_dir,
                    "timeout": args.timeout,
                },
                dry_run=args.dry_run,
                force=args.force,
            )
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "video":
            res = run_single_job(
                flow,
                {
                    "type": "video",
                    "prompt": args.prompt,
                    "model": args.model,
                    "video_mode": args.video_mode,
                    "aspect": args.aspect,
                    "duration": args.duration,
                    "resolution": args.resolution,
                    "count": args.count,
                    "ref": args.ref,
                    "start_frame": args.start_frame,
                    "end_frame": args.end_frame,
                    "upscale": args.upscale,
                    "out": args.out,
                    "out_dir": args.out_dir,
                    "timeout": args.timeout,
                },
                dry_run=args.dry_run,
                force=args.force,
            )
            if as_json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "batch":
            jobs = load_manifest(Path(args.manifest).expanduser())
            report_path = Path(args.report).expanduser() if args.report else None
            results = []
            job_interval = max(0.0, float(getattr(args, "job_interval", 20.0) or 0.0))
            for idx, job in enumerate(jobs, 1):
                if args.out_dir and not job.get("out") and not job.get("out_dir"):
                    job = {**job, "out_dir": args.out_dir}
                log(f"=== Job {idx}/{len(jobs)}: {job.get('id') or job.get('type')} ===")
                try:
                    r = run_single_job(flow, job, dry_run=args.dry_run, force=args.force)
                    results.append({"id": job.get("id"), **r})
                    if not r.get("skipped") and not r.get("dryRun") and job_interval > 0 and idx < len(jobs):
                        log(f"  [Cooldown] Waiting {job_interval:.0f}s before next job...")
                        time.sleep(job_interval)
                except Exception as exc:
                    log(f"  [FAILED] {exc}")
                    results.append({"id": job.get("id"), "ok": False, "error": str(exc)})
                    if re.search(r"unusual activity|recaptcha|captcha|not signed in", str(exc), re.I):
                        log("  [ABORT] Flow reported unusual activity or CAPTCHA; stopping remaining batch jobs.")
                        if report_path:
                            report_path.parent.mkdir(parents=True, exist_ok=True)
                            report_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
                        break
                if report_path:
                    report_path.parent.mkdir(parents=True, exist_ok=True)
                    report_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
            if as_json:
                print(json.dumps(results, ensure_ascii=False, indent=2))
            return 0 if all(r.get("ok") or r.get("skipped") or r.get("dryRun") for r in results) else 1

        return 0
    finally:
        drv.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nInterrupted", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
