#!/usr/bin/env python3
"""Lightweight pure-stdlib local HTTP bridge between flow_cli.py and the Chrome MV3 extension.

Security defaults:
- Binds strictly to 127.0.0.1 (never exposed to LAN).
- Optional shared secret via --token / FLOW_BRIDGE_TOKEN.
- Never stores cookies, credentials, or user prompts on disk.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import queue
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("FLOW_BRIDGE_PORT", "18790"))
DEFAULT_TOKEN = os.environ.get("FLOW_BRIDGE_TOKEN", "").strip()
CLIENT_STALE_SECONDS = 75.0


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


class BridgeHub:
    """Thread-safe command broker between local CLI callers and connected Chrome extension clients."""

    def __init__(self, token: str = "") -> None:
        self.token = token.strip()
        self._lock = threading.Lock()
        self._clients: dict[str, dict[str, Any]] = {}
        self._queues: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}

    def verify_token(self, headers: Any) -> bool:
        if not self.token:
            return True
        auth = str(headers.get("Authorization") or "").strip()
        custom = str(headers.get("X-Flow-Bridge-Token") or "").strip()
        if custom == self.token:
            return True
        if auth.lower().startswith("bearer ") and auth[7:].strip() == self.token:
            return True
        return False

    def register_client(self, payload: dict[str, Any]) -> dict[str, Any]:
        client_id = str(payload.get("clientId") or "").strip() or f"ext-{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._lock:
            self._clients[client_id] = {
                "clientId": client_id,
                "extensionVersion": str(payload.get("extensionVersion") or "1.0.0"),
                "supportedActions": list(payload.get("supportedActions") or []),
                "transport": str(payload.get("transport") or "http-longpoll"),
                "lastSeenTs": now,
                "lastSeenAt": utc_now_iso(),
            }
            self._queues.setdefault(client_id, queue.Queue())
            return dict(self._clients[client_id])

    def _prune_stale_locked(self) -> None:
        cutoff = time.time() - CLIENT_STALE_SECONDS
        stale = [cid for cid, info in self._clients.items() if float(info.get("lastSeenTs", 0)) < cutoff]
        for cid in stale:
            self._clients.pop(cid, None)
            self._queues.pop(cid, None)

    def list_clients(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_stale_locked()
            out = []
            for info in self._clients.values():
                item = dict(info)
                item.pop("lastSeenTs", None)
                out.append(item)
            out.sort(key=lambda c: str(c.get("lastSeenAt") or ""), reverse=True)
            return out

    def poll_command(self, client_id: str, metadata: dict[str, Any], wait_seconds: float = 22.0) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            if client_id not in self._clients:
                self._clients[client_id] = {
                    "clientId": client_id,
                    "extensionVersion": str(metadata.get("extensionVersion") or "1.0.0"),
                    "supportedActions": list(metadata.get("supportedActions") or []),
                    "transport": "http-longpoll",
                    "lastSeenTs": now,
                    "lastSeenAt": utc_now_iso(),
                }
            else:
                self._clients[client_id]["lastSeenTs"] = now
                self._clients[client_id]["lastSeenAt"] = utc_now_iso()
                if metadata.get("supportedActions"):
                    self._clients[client_id]["supportedActions"] = list(metadata["supportedActions"])
                if metadata.get("extensionVersion"):
                    self._clients[client_id]["extensionVersion"] = str(metadata["extensionVersion"])
            q = self._queues.setdefault(client_id, queue.Queue())

        try:
            cmd = q.get(timeout=max(1.0, min(wait_seconds, 25.0)))
        except queue.Empty:
            with self._lock:
                if client_id in self._clients:
                    self._clients[client_id]["lastSeenTs"] = time.time()
                    self._clients[client_id]["lastSeenAt"] = utc_now_iso()
            return None

        with self._lock:
            if client_id in self._clients:
                self._clients[client_id]["lastSeenTs"] = time.time()
                self._clients[client_id]["lastSeenAt"] = utc_now_iso()
        return cmd

    def submit_result(self, req_id: str, result_payload: dict[str, Any]) -> bool:
        with self._lock:
            slot = self._pending.get(req_id)
            if not slot:
                return False
            ev, holder = slot
            holder.update(result_payload)
            ev.set()
            return True

    def dispatch(self, action: str, args: dict[str, Any], timeout_s: float = 55.0) -> dict[str, Any]:
        req_args = dict(args or {})
        preferred_client = str(req_args.pop("clientId", "") or "").strip()

        with self._lock:
            self._prune_stale_locked()
            if not self._clients:
                raise RuntimeError(
                    "No Chrome extension connected to local bridge. "
                    "Load ./extension in chrome://extensions and ensure Chrome is open."
                )
            if preferred_client and preferred_client in self._clients:
                cid = preferred_client
            else:
                ordered = sorted(
                    self._clients.values(),
                    key=lambda c: float(c.get("lastSeenTs", 0)),
                    reverse=True,
                )
                cid = ordered[0]["clientId"]
            q = self._queues.setdefault(cid, queue.Queue())
            req_id = uuid.uuid4().hex
            ev = threading.Event()
            holder: dict[str, Any] = {}
            self._pending[req_id] = (ev, holder)

        q.put({"id": req_id, "action": action, "args": req_args})
        finished = ev.wait(timeout=max(2.0, timeout_s))

        with self._lock:
            self._pending.pop(req_id, None)

        if not finished:
            raise TimeoutError(f"Extension timed out executing '{action}' after {timeout_s:.1f}s")
        return holder


def make_handler(hub: BridgeHub) -> type[BaseHTTPRequestHandler]:
    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep stdout quiet except startup/errors unless verbose is enabled
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Flow-Bridge-Token")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:  # noqa: N802
            self._send_json(HTTPStatus.OK, {"ok": True})

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                if not hub.verify_token(self.headers):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                    return
                clients = hub.list_clients()
                rec = clients[0]["clientId"] if clients else None
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "bridge": "google-flow-cli",
                        "clients": clients,
                        "browserSession": {"recommendedClientId": rec},
                    },
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not hub.verify_token(self.headers):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "Unauthorized"})
                return
            parsed = urlparse(self.path)
            try:
                payload = self._read_json()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            if parsed.path == "/ext/register":
                info = hub.register_client(payload)
                self._send_json(HTTPStatus.OK, {"ok": True, "client": info})
                return

            if parsed.path == "/ext/poll":
                client_id = str(payload.get("clientId") or "").strip()
                if not client_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing clientId"})
                    return
                wait_s = float(payload.get("waitSec") or 22.0)
                cmd = hub.poll_command(client_id, payload, wait_seconds=wait_s)
                self._send_json(HTTPStatus.OK, {"ok": True, "command": cmd})
                return

            if parsed.path == "/ext/result":
                req_id = str(payload.get("id") or "").strip()
                if not req_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing id"})
                    return
                matched = hub.submit_result(
                    req_id,
                    {
                        "ok": bool(payload.get("ok")),
                        "result": payload.get("result"),
                        "error": payload.get("error"),
                    },
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "matched": matched})
                return

            if parsed.path == "/agent/call":
                action = str(payload.get("action") or "").strip()
                args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
                if not action:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Missing action"})
                    return
                timeout_ms = float(args.get("timeoutMs") or 55000)
                timeout_s = max(5.0, min(timeout_ms / 1000.0 + 5.0, 180.0))
                try:
                    res = hub.dispatch(action, args, timeout_s=timeout_s)
                except TimeoutError as exc:
                    self._send_json(HTTPStatus.GATEWAY_TIMEOUT, {"ok": False, "error": str(exc)})
                    return
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                    return
                status = HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_GATEWAY
                self._send_json(status, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    return BridgeHandler


def start_bridge_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, token: str = DEFAULT_TOKEN) -> tuple[ThreadingHTTPServer, BridgeHub]:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Refusing to bind bridge to a non-loopback address for security.")
    hub = BridgeHub(token=token)
    server = ThreadingHTTPServer((host, port), make_handler(hub))
    server.daemon_threads = True
    return server, hub


def main() -> int:
    parser = argparse.ArgumentParser(description="Local HTTP bridge for google-flow-cli Chrome extension")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Loopback host (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Loopback port (default: {DEFAULT_PORT})")
    parser.add_argument("--token", default=DEFAULT_TOKEN, help="Optional shared secret token (or set FLOW_BRIDGE_TOKEN)")
    args = parser.parse_args()

    server, _ = start_bridge_server(host=args.host, port=args.port, token=args.token)
    print(f"[google-flow-cli bridge] Listening on http://{args.host}:{args.port} (loopback only)", flush=True)
    if args.token:
        print("[google-flow-cli bridge] Auth token enabled.", flush=True)
    print("[google-flow-cli bridge] Load ./extension in chrome://extensions to connect.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[google-flow-cli bridge] Shutting down.", flush=True)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
