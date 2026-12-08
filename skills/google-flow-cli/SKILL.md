---
name: google-flow-cli
description: Generate 4K images (Nano Banana 2.1) and 720p/1080p native-audio videos (Omni 1.2 Flash / Veo 3.1) on Google Flow from the terminal via your own logged-in Chrome extension bridge or direct CDP.
---

# google-flow-cli Skill

Use this skill when the user wants an AI Agent to generate images or videos using their own **Google One / Google Flow** subscription credits instead of paying separate API billing.

## Prerequisites

1. Chrome is open and signed into `https://flow.google.com/` with an active Flow project tab.
2. Either:
   - **Mode A (Recommended — Chrome Plugin Bridge, no Chrome restart)**: Load `./extension` via `chrome://extensions/` (Developer Mode -> Load Unpacked) and start `python3 bridge.py` in a terminal (`http://127.0.0.1:18790`); OR
   - **Mode B (Direct CDP)**: Chrome is running with local remote debugging enabled (`--backend cdp`).

## Workflow

1. **Inspect remaining credits (0 cost)**:
   ```bash
   python3 flow_cli.py status --json
   ```
2. **Generate 4K image (Nano Banana 2.1)**:
   ```bash
   python3 flow_cli.py image \
     --prompt "<detailed visual prompt>" \
     --model nano-banana-2.1 --aspect 16:9 --upscale 4k \
     --out ./out/hero.jpg
   ```
3. **Generate video (Omni 1.2 Flash)**:
   - Draft / rapid check (8s = 8 credits -> 0-credit upscale to 720p):
     ```bash
     python3 flow_cli.py video \
       --prompt "<camera motion + lighting + ambient audio>" \
       --model omni-1.2-flash --aspect 16:9 --resolution 360p --duration 8 \
       --upscale 720p-upscaled --out ./out/draft.mp4
     ```
   - Final crisp clip (8s = 24 credits -> 0-credit upscale to 1080p):
     ```bash
     python3 flow_cli.py video \
       --prompt "<camera motion + lighting + ambient audio>" \
       --model omni-1.2-flash --aspect 16:9 --resolution 720p --duration 8 \
       --upscale 1080p --out ./out/final-1080p.mp4
     ```
4. **Reuse verified live-action cinema templates (anti-plastic realism)**:
   - See `templates/live-action-cinema-pack.json` (`templates/01_*.json` – `templates/10_*.json`) for 10 photorealistic 9:16 genres (neo-noir rain, cafe blue-hour cinema, Paris silk lookbook, misty bamboo wuxia, barista craft, sunrise runner, Michelin chef fire, dusk GT coupe, macro perfume, backlit gardenia).
   - Always lock the photorealistic keyframe first at **0 credits** (`Nano Banana 2.1`), inspect for natural skin texture & motivated lighting, then animate with `Omni 1.2 Flash` (`360p 8s` = 8 credits -> `0-credit 720p-upscaled`, or `720p 8s` = 24 credits -> `0-credit 1080p`).
5. **Batch pipeline (resume-safe)**:
   ```bash
   python3 flow_cli.py batch --manifest ./manifest.example.json --report ./out/report.json
   ```
   Existing outputs larger than 1 KB are automatically skipped unless `--force` is passed.

## Safety Rules

- Run `--dry-run` before batch video generation whenever the user has not confirmed the credit budget.
- Stop immediately if Chrome displays a Google Sign-In screen or CAPTCHA; ask the user to resolve it in Chrome directly.
- Never expose `bridge.py` outside `127.0.0.1`.
