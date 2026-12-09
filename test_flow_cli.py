#!/usr/bin/env python3
"""Unit and local loopback integration tests for google-flow-cli (pure stdlib unittest)."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

import bridge
import flow_cli


class TestCreditAndUpscaleRules(unittest.TestCase):
    def test_360p_rejects_1080p_and_4k_upscale(self) -> None:
        with self.assertRaises(ValueError):
            flow_cli.validate_video_upscale("omni-1.2-flash", "360p", "1080p")
        with self.assertRaises(ValueError):
            flow_cli.validate_video_upscale("omni-1.2-flash", "360p", "4k")

    def test_valid_upscale_combinations(self) -> None:
        flow_cli.validate_video_upscale("omni-1.2-flash", "360p", "720p-upscaled")
        flow_cli.validate_video_upscale("omni-1.2-flash", "720p", "1080p")
        flow_cli.validate_video_upscale("omni-1.2-flash", "720p", "4k")

    def test_omni_credit_math(self) -> None:
        e_360 = flow_cli.estimate_credits(
            "video", model="omni-1.2-flash", resolution="360p", duration=8, count=1, upscale="720p-upscaled"
        )
        self.assertEqual(e_360["generationCredits"], 8)
        self.assertEqual(e_360["upscaleCredits"], 0)
        self.assertEqual(e_360["totalCredits"], 8)

        e_720 = flow_cli.estimate_credits(
            "video", model="omni-1.2-flash", resolution="720p", duration=8, count=2, upscale="1080p"
        )
        self.assertEqual(e_720["generationCredits"], 48)
        self.assertEqual(e_720["upscaleCredits"], 0)
        self.assertEqual(e_720["totalCredits"], 48)

        # 11-15s doubles per extra second: 10*3 + 5*6 = 60, +50 for 4K upscale
        e_15_4k = flow_cli.estimate_credits(
            "video", model="omni-1.2-flash", resolution="720p", duration=15, count=1, upscale="4k"
        )
        self.assertEqual(e_15_4k["generationCredits"], 60)
        self.assertEqual(e_15_4k["upscaleCredits"], 50)
        self.assertEqual(e_15_4k["totalCredits"], 110)

    def test_image_ultra_zero_credits(self) -> None:
        est = flow_cli.estimate_credits("image", model="nano-banana-2.1", upscale="4k", ultra_tier=True)
        self.assertEqual(est["totalCredits"], 0)

        est_nb3 = flow_cli.estimate_credits(
            "image", model="nano-banana-3", resolution="2k", upscale="8k", ultra_tier=True
        )
        self.assertEqual(est_nb3["totalCredits"], 0)
        self.assertEqual(est_nb3["model"], "Nano Banana 3")

    def test_8k_upscale_requires_nano_banana_3_2k(self) -> None:
        with self.assertRaises(ValueError):
            flow_cli.validate_image_upscale("nano-banana-2.1", "1k", "8k")
        with self.assertRaises(ValueError):
            flow_cli.validate_image_upscale("nano-banana-3", "1k", "8k")
        flow_cli.validate_image_upscale("nano-banana-3", "2k", "8k")


class TestManifestAndOutputs(unittest.TestCase):
    def test_load_json_and_jsonl_manifests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p_json = Path(td) / "jobs.json"
            p_json.write_text(json.dumps([{"id": "a", "type": "image", "prompt": "cat"}]), encoding="utf-8")
            self.assertEqual(len(flow_cli.load_manifest(p_json)), 1)

            p_jsonl = Path(td) / "jobs.jsonl"
            p_jsonl.write_text(
                "# comment\n"
                + json.dumps({"id": "b", "type": "image", "prompt": "dog"})
                + "\n"
                + json.dumps({"id": "c", "type": "video", "prompt": "bird"})
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual([j["id"] for j in flow_cli.load_manifest(p_jsonl)], ["b", "c"])

    def test_resolve_output_paths(self) -> None:
        p = Path("/tmp/demo.jpg")
        self.assertEqual(flow_cli.resolve_output_paths(p, None, "x", ".jpg", 1), [p])
        self.assertEqual(
            flow_cli.resolve_output_paths(p, None, "x", ".jpg", 2),
            [Path("/tmp/demo_1.jpg"), Path("/tmp/demo_2.jpg")],
        )

    def test_cli_parser_accepts_subcommands(self) -> None:
        parser = flow_cli.build_parser()
        args = parser.parse_args(["video", "--prompt", "hello", "--resolution", "720p", "--upscale", "1080p", "--dry-run"])
        self.assertEqual(args.cmd, "video")
        self.assertEqual(args.upscale, "1080p")
        self.assertTrue(args.dry_run)

        img_args = parser.parse_args(
            ["--action-delay", "2.0", "image", "--prompt", "bottle", "--model", "nano-banana-3", "--resolution", "2k", "--thinking", "high", "--upscale", "8k"]
        )
        self.assertEqual(img_args.cmd, "image")
        self.assertEqual(img_args.model, "nano-banana-3")
        self.assertEqual(img_args.resolution, "2k")
        self.assertEqual(img_args.upscale, "8k")
        self.assertEqual(img_args.action_delay, 2.0)

        ext_args = parser.parse_args(["extract", "--asset", "Woman", "--out-dir", "/tmp/layers", "--download-only"])
        self.assertEqual(ext_args.cmd, "extract")
        self.assertEqual(ext_args.asset, "Woman")
        self.assertTrue(ext_args.download_only)

        b_args = parser.parse_args(["batch", "--manifest", "jobs.json", "--job-interval", "20"])
        self.assertEqual(b_args.cmd, "batch")
        self.assertEqual(b_args.job_interval, 20.0)


class TestLocalBridgeRoundTrip(unittest.TestCase):
    def test_bridge_security_rejects_non_loopback(self) -> None:
        with self.assertRaises(ValueError):
            bridge.start_bridge_server(host="0.0.0.0", port=0)

    def test_bridge_and_backend_end_to_end(self) -> None:
        token = "unit-test-secret"
        server, _hub = bridge.start_bridge_server(host="127.0.0.1", port=0, token=token)
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        stop_worker = threading.Event()

        def fake_extension_worker() -> None:
            headers = {"Content-Type": "application/json", "X-Flow-Bridge-Token": token}
            while not stop_worker.is_set():
                req = urllib.request.Request(
                    f"{base_url}/ext/poll",
                    data=json.dumps(
                        {
                            "clientId": "ext-test-1",
                            "extensionVersion": "1.0.0",
                            "supportedActions": ["tabs", "open_url", "key", "page.cdp", "page.click", "page.type", "page.upload"],
                            "waitSec": 1.0,
                        }
                    ).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                except Exception:
                    return
                cmd = data.get("command")
                if not cmd:
                    continue
                if cmd["action"] == "tabs":
                    result = {"tabs": [{"id": 42, "url": "https://flow.google.com/project/demo-123", "title": "Flow"}]}
                elif cmd["action"] == "execute" and cmd["args"].get("action") == "page.cdp":
                    result = {"result": {"result": {"result": {"value": "ok-from-fake-tab"}}}}
                else:
                    result = {"echo": cmd["action"]}
                rep = urllib.request.Request(
                    f"{base_url}/ext/result",
                    data=json.dumps({"id": cmd["id"], "ok": True, "result": result}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                urllib.request.urlopen(rep, timeout=5).read()

        worker_thread = threading.Thread(target=fake_extension_worker, daemon=True)
        worker_thread.start()

        try:
            # Wait briefly for fake extension to register via /ext/poll
            deadline = time.time() + 3.0
            while time.time() < deadline:
                h = flow_cli._bridge_health(base_url, token=token)
                if h and h.get("clients"):
                    break
                time.sleep(0.05)

            backend = flow_cli.BridgeBackend(bridge_url=base_url, token=token)
            tab_id = backend.attach_flow_tab()
            self.assertEqual(tab_id, "42")
            self.assertTrue(backend.supports_upload)
            val = backend.eval_js("1 + 1")
            self.assertEqual(val, "ok-from-fake-tab")
        finally:
            stop_worker.set()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
