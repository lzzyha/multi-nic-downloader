# Multi-NIC Downloader

Split one file into HTTP Range chunks, pull them through several network adapters at the same time, and stitch them back into a single file. The UI is a plain HTML page; the actual transfer is done by a tiny local engine written with the **Python standard library only** — nothing to `pip install`.

> 中文说明：[README.md](README.md) · Requirements: [docs/REQUIREMENTS.en.md](docs/REQUIREMENTS.en.md) / [docs/REQUIREMENTS.zh.md](docs/REQUIREMENTS.zh.md)

---

## Features

- **True multi-adapter download** — every worker socket is bound to the source IP of the adapter you select (`source_address`), so traffic is spread across real interfaces instead of one default route.
- **Smart chunking** — the file is pre-allocated as a `.part` file and divided into fixed-size chunks, each fetched with `Range: bytes=start-end` and written at its own offset.
- **Smart worker allocation** — the built-in speed test measures each adapter; worker count is proportional to measured throughput, and because all workers pull from one shared chunk queue, the faster link keeps taking more work.
- **Live per-adapter telemetry** — each task shows total progress, aggregate speed, ETA, and the instantaneous speed plus connection count of **every adapter**, with the progress bar segmented and colour-coded per adapter.
- **Resume anywhere** — pause, cancel, or stop the engine; unfinished chunks are persisted in `data/state/` and continue from where they stopped.
- **Integrity check** — file size by default, optional MD5 calculation, and an optional expected MD5 that fails the task loudly on mismatch.
- **URL library** — saved downloads with size/notes, refill with one click, or paste many URLs to queue them in one go.
- **Site presets** — mirror entry points you can add or remove; click to drop the base URL into the input.
- **Bilingual UI** — Chinese / English toggle in the header, remembered per browser.

## Quick start

1. Install Python 3.8+ (on Windows tick “Add python.exe to PATH”).
2. Double-click `start.bat` (or `./start.sh` on Linux/macOS). The browser opens <http://127.0.0.1:8777/>.
3. Pick adapters → **Speed test** → paste a URL → choose the save folder → **Start download**.

Manual start:

```bash
python server.py                # 127.0.0.1:8777 by default
MND_PORT=9000 python server.py  # custom port (Windows: set MND_PORT=9000)
```

The engine listens on loopback only and is never exposed to the LAN.

## UI at a glance

| Panel | What it does |
| --- | --- |
| Left · Adapters | Compact summary of the selected adapters; **Configure adapters** opens a dialog with select all / none / speed test, confirm to apply |
| Left · Options | Total connections (2–32), chunk size (2–64 MB), verification mode, expected MD5 |
| Right · Top | URLs (multi-line batch), URL library, site presets, save folder (click for the native folder dialog), probe / save / start |
| Right · Middle | Active downloads: progress, aggregate speed, ETA, per-adapter speed and connections |
| Right · Bottom | Finished downloads (MD5, path, copy) and the console |

The start button is enabled only when the URL is valid, at least one adapter is selected, and the engine is online. On submit the URL box is cleared automatically.

## How it works

```
        ┌──────────── engine (server.py) ───────────┐
URL ──▶ │ 1. probe size + Range support             │
        │ 2. split into N chunks, pre-allocate .part│
        │ 3. k threads per adapter, bound source IP │
        │    GET Range: bytes=start-end             │
        │ 4. seek + write at each chunk offset      │
        │ 5. verify size / MD5, rename to final name│
        └───────────────────────────────────────────┘
```

- A shared chunk queue means an idle worker immediately grabs the next chunk, so the faster adapter absorbs the backlog automatically.
- Workers per adapter = `total connections × (adapter weight / sum of weights)`, so a slow link still gets its share.
- A failing chunk is retried up to 6 times with exponential backoff, then released back to the queue for another adapter to pick up.
- Three User-Agents (`curl`, browser, `wget`) are tried during probing, because some mirrors reject browser UAs while some CDNs reject curl.

## Measured on this machine (two Wi-Fi adapters on the same AP)

| Scenario | Single adapter | Two adapters, chunked |
| --- | --- | --- |
| Overseas test file, 40 MB | 1.20 MB/s | 1.94 MB/s (≈1.6×) |
| Domestic mirror, 40 MB | 2.21 MB/s | 2.03 MB/s (no gain) |

**Chunking across adapters adds up only when the server limits per client.** If the host throttles per public IP and both adapters share the same NAT, there is nothing to gain; across different carriers, or against per-connection limits, the gain is real.

## FAQ

**“Engine offline”** — start `start.bat` / `python server.py`. If you changed the port, open `http://127.0.0.1:<port>/`. When using the published online page, it still talks to `127.0.0.1:8777`, so the engine must be running locally.

**“No range support”** — the server does not advertise `Accept-Ranges` or ignores `Range`; such sources can only be downloaded with a single stream.

**Where is state stored?** `data/settings.json`, `data/history.json`, `data/state/*.json`. Delete `data/` to reset.

**Still `.iso.part` after it finished?** `.part` is the in-progress placeholder; a successful task renames it to the final name (`.iso`). Seeing `.part` usually means the task is still running, was paused/interrupted, or failed verification (the card shows why: size mismatch / MD5 mismatch / file locked). On startup the engine repairs `.part` files whose task already finished, and two concurrent tasks with the same name reserve `name (1).iso` instead of overwriting each other.

**Is MD5 checked before downloading?** No — an MD5 can only be computed over the whole file. Before starting we probe the URL, size, Range support and plan the chunks; after finishing we verify the size and, if enabled, compute the MD5 and compare it with your expected value (mismatch fails the task and keeps the `.part`).

## HTTP API

| Method | Path | Description |
| --- | --- | --- |
| GET | `/api/env` | adapters + current settings |
| POST | `/api/probe` | `{url}` → size / range support |
| POST | `/api/measure` | `{nics:[ip], url?}` → measured MB/s per adapter |
| POST | `/api/tasks` | `{urls, nics, save_dir, connections, chunk_size, verify, expected_md5}` |
| POST | `/api/pick-dir` | Opens the native folder picker, returns the chosen path |
| POST | `/api/reveal` | `{path}` reveals the finished file in Explorer/Finder |
| GET | `/api/tasks` | all task snapshots, including per-adapter speed |
| POST | `/api/tasks/{id}/pause\|resume\|cancel` | task control |
| DELETE | `/api/tasks/{id}` | remove task |
| GET/POST | `/api/history` | URL library |
| GET/POST | `/api/settings` | settings |

## Platform support

- Windows 10/11 — adapter enumeration via PowerShell (verified)
- Linux — `ip -o -4 addr` (verified)
- macOS — `ifconfig` (untested)

## License

MIT

## Use it from an AI agent

**CLI** (any agent that can run a command)

```
mnd download https://example.com/big.iso --dir D:\Downloads --nics "WLAN 2" "WLAN 3" "WLAN 5" --conns 16
```

**MCP** (stdio, no dependencies) — register `mcp_server.py` or the `mnd-mcp.cmd` shim:

```json
{ "mcpServers": { "multi-nic-downloader": { "command": "C:\\Users\\<you>\\bin\\mnd-mcp.cmd", "args": [] } } }
```

Tools: `mnd_nics`, `mnd_probe`, `mnd_download`, `mnd_tasks`, `mnd_task`, `mnd_control`.

## Is chunk allocation dynamic?

Yes. Chunks have no fixed owner: every connection pulls from one shared queue, so the fastest adapter keeps taking new chunks and does proportionally more work (measured on three adapters: 52% / 35% / 12%). The bandwidth ratio from the speed test only sets the initial connection count; when one adapter stays 1.8x faster, it gets extra workers at runtime (capped at 40% of the total).

## What if an adapter is unplugged mid-download?

- **At submit time**: adapters are matched by IP against the adapters currently online, so a missing one is simply skipped; if none match, it falls back to the first non-virtual adapter.
- **While running**: as soon as a worker hits an address-unavailable / no-route error, that adapter is marked dead and stops retrying. Its unfinished chunks go back to the shared queue and the remaining adapters pick them up; the task stays running, only slower.
- **All adapters gone**: the task turns into error but keeps the `.part` file. Plug back in and press resume: the task re-resolves adapters by name (a new IP still works) and drops the ones that are gone.

Verified by disabling WLAN 4 mid-download: the 11MB file still finished at 100% and passed verification, the dead adapter having moved only 0.2MB.

## Several agents downloading at once

No corruption, but there is queueing:

- Names are reserved exclusively with `xb`; collisions become `name (1)`, `name (2)`
- Each task keeps its own resume-state file, so tasks never touch each other
- If the same URL is already downloading into the same folder, `mnd download` / `mnd_download` reuses that task and returns `"reused": true` instead of starting a second copy
- Single engine instance: CLI and MCP take a file lock (`data/engine.lock`) so a cold start never spawns several engines
- `max_running` (default 2) caps concurrency; extra tasks queue. The CLI waits up to 30 minutes by default, then returns the task id instead of cancelling
- `save_dir` is a global setting, so pass `--dir` explicitly when agents run in parallel

