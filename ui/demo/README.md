# Servitor UI demo and screenshot harness

The demo renders both UIs against mock fixtures — no guest, VM, or `pi` process. Capability atoms and shipped presets, prompts, default tools, models, catalogue/grant hashes, and the config footprint are read from `agent-config/`; the guest state root, node path, and browser port bases are read from `deploy/guest/servitor.service`, `deploy/guest/build.sh`, and `.env.example`, so the fixtures stay aligned with what the repo declares. Session launch lines, config versions (v2/v1), usage meters, media/download/archive bytes, and the frames broadcast on live replies are representative demo fixtures, not guest data.

## Run and review

```bash
make demo        # builds ui/dist, then serves the mock fixtures
```

The mock server prints both URLs (default port 8472, override with `DEMO_PORT`):

- phone UI: `http://127.0.0.1:8472/`
- desktop console: `http://127.0.0.1:8472/desktop`

Five sample sessions cover the screens: `s-demo` (rich chat transcript with thinking, tools, a compaction marker, files), `s-dialog` (running session with a pending extension dialog and a browser handoff), `s-strict` (read-only), `s-write` (update waiting / new extension), and `s-idle` (held bytes with a GC countdown). The demo also has fixtures for files, kept shelf, library, findings queue, models, capabilities, and usage meters.

The mock implements ETag/304 revalidations, SSE streams with validation and projection, and SPA static containment for the demo routes. Panel action routes and the browser viewer websocket are not implemented; browser frame and thumbnail responses are sample JPEG bytes, and downloads and archive entries are placeholder bytes. The browser tab renders an idle placeholder when the browser is up with no viewer connected (both shells).

## Screenshots

```bash
make demo-shots                     # desktop 1920×1080 + phone 390×844
node ui/demo/screenshot.mjs --out DIR
node ui/demo/screenshot.mjs --only desktop-chat
```

Headless Chromium is driven over CDP (set `CHROMIUM` to override the binary).
Captures include desktop sessions, chat top/bottom, chat expanded, files,
browser, dialog, dialog browser, kept, findings, new-session, model picker,
capabilities, plus phone sessions/chat for comparison. Output defaults to
`ui/demo/screenshots/`, which is gitignored; the demo and test trees are
excluded from the UI source hash in `deploy/sync.sh`.

## Files

| file | purpose |
|---|---|
| `mock-server.mjs` | static `ui/dist` server + mock `/api/v1` backend |
| `fixtures.mjs` | sample sessions, messages, files, kept/lib, findings, browser, usage |
| `sample-frame.jpg` | sample JPEG bytes served as browser frames/thumbnails and image downloads |
| `screenshot.mjs` | CDP screenshot capture for the review set |
