# AGENTS.md — google-flow-cli

This repository provides a local Chrome MV3 extension + pure-Python stdlib CLI (`flow_cli.py`) so AI coding agents can invoke Google Flow on the user's own already-logged-in Chrome browser.

## Operating Contract for AI Agents

1. **Always check status first (0 credits)**:
   ```bash
   python3 flow_cli.py status --json
   ```
   Verify a backend (`bridge` or `cdp`) is connected and read the remaining Flow credit balance before running generation jobs.
2. **Estimate & dry-run before spending credits**:
   - Offline estimate (0 browser calls): `python3 flow_cli.py estimate --type video --resolution 720p --duration 8 --upscale 1080p`
   - UI dry-run (fills settings/prompt without clicking Generate): append `--dry-run`
3. **Follow verified 2026 upscale rules**:
   - **Images (`nano-banana-2.1`)**: default `--upscale 4k` (0 credits on Ultra, does not draw from video pool).
   - **Draft / batch videos (`omni-1.2-flash`)**: `--resolution 360p --upscale 720p-upscaled` (1 credit/sec <=10s, 0-credit upscale to 720p).
   - **Final 1080p videos (`omni-1.2-flash`)**: `--resolution 720p --upscale 1080p` (3 credits/sec <=10s, 0-credit upscale to 1080p; Ultra can use `--upscale 4k` for +50 credits).
   - Never pass `--resolution 360p --upscale 1080p` (360p only upscales to `720p-upscaled`).
   - Keep `Omni 1.2 Flash` on `--video-mode ingredients` (default).
   - Keep local `--ref` images under 2 MB JPEG for fast browser upload.
4. **Hard compliance boundaries**:
   - Never attempt to bypass Google Sign-In, CAPTCHA challenges, quota limits, or billing rules.
   - If `flow_cli.py` exits reporting a sign-in page or CAPTCHA, stop immediately and ask the user to complete it manually in Chrome.
   - Never bind `bridge.py` to a non-loopback host (`0.0.0.0` is blocked by code).
