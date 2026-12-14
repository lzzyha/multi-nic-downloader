# Requirements · Multi-NIC Downloader

Version 1.0.0 · Status: implemented · 中文版：[REQUIREMENTS.zh.md](REQUIREMENTS.zh.md)

## 1. Background

A single adapter is often the bottleneck: weak Wi-Fi, carrier shaping, or per-connection limits on the file host. Machines frequently have several usable adapters (built-in Wi-Fi plus a USB dongle, dual Ethernet). Splitting one file into HTTP Range chunks and pulling them through several adapters in parallel can add the bandwidths together, where the server allows it.

Existing tools either require a heavy client, cannot show per-adapter speed, or need dedicated link-aggregation hardware. The goal is a **single HTML page you can just open, backed by a small local engine**.

## 2. Goals

| ID | Goal | Acceptance |
| --- | --- | --- |
| G1 | Download one file through several adapters at once | Both adapters carry traffic; final file is byte-exact |
| G2 | Freely choose which adapters participate | Any subset works; tasks only use the selected ones |
| G3 | Smart chunking and worker allocation | Connections allocated by measured weight; shared queue favours faster links |
| G4 | Live per-adapter speed display | Each task card shows instantaneous MB/s and connections per adapter |
| G5 | Zero-deployment UI | One self-contained HTML file; engine starts with one command |
| G6 | Site and URL management | Save/refill URLs, custom site presets |

## 3. Functional requirements

### 3.1 Adapters
- F1.1 Enumerate all up adapters with name, description, IPv4, link rate, default-route flag.
- F1.2 Multi-select; block submission with a hint when nothing is selected.
- F1.3 One-click speed test: concurrent 4 MB Range request per adapter, reported in MB/s and used as weight.
- F1.4 Flag virtual adapters (VMware / Hyper-V / VPN) to avoid mis-selection.

### 3.2 URLs and sites
- F2.1 Multi-line paste, batch task creation.
- F2.2 Probe before download: size, `Range` support, final filename.
- F2.3 Optional backup mirror list (accepted, reserved for scheduling).
- F2.4 Site presets: add/remove chips, click to fill the input.
- F2.5 URL library: save URL, size, note; refill or delete.

### 3.3 Transfer
- F3.1 HTTP `Range` chunking, chunk size 2/4/8/16/32/64 MB.
- F3.2 Connections per adapter proportional to weight, summing to the configured total.
- F3.3 Chunks written into a pre-allocated `.part` file, atomically renamed on success, auto-suffixed on name clash.
- F3.4 Failed chunk retried up to 6 times with exponential backoff, then returned to the queue for another adapter.
- F3.5 Pause / resume / cancel / delete; no growth while paused.
- F3.6 Resume after restart: state persisted under `data/state/`, restored as paused.
- F3.7 Task queue with a configurable concurrency limit (default 2).

### 3.4 Status and verification
- F4.1 One-second sampling of aggregate speed, per-adapter speed, percentage and ETA.
- F4.2 Progress bar segmented and coloured by per-adapter downloaded bytes.
- F4.3 Verify file size; optional MD5; optional expected MD5 that fails the task on mismatch.
- F4.4 Error text surfaced on the task card.

### 3.5 UI
- F5.1 Single HTML file, no external dependencies, vanilla JS.
- F5.2 Chinese/English toggle, remembered locally.
- F5.3 Dark theme, desktop first, single column on narrow screens.
- F5.4 Engine status indicator with startup guidance when offline.
- F5.5 Rolling console of the last 300 log lines.
- F5.6 Adapter selection lives in a dedicated dialog (select all / none / speed test / confirm / cancel); the main screen keeps only a compact summary of the selection.
- F5.7 Right column, top to bottom: URL + save folder + start button → active downloads → finished list + console.
- F5.8 Clicking the save folder opens the native folder dialog and persists the choice.
- F5.9 The start button is enabled only when the URL is a valid http/https address, at least one adapter is selected, and the engine is online; the URL box clears after a successful submit.

## 4. Non-functional requirements

- N1 Engine uses only the Python 3.8+ standard library — no third-party packages.
- N2 Binds `127.0.0.1` only; CORS enabled so the published page can reach the local engine.
- N3 A 100 MB task at 2 MB/s stays CPU-negligible; writes are seek-based, never buffered in memory.
- N4 Settings, URL library and task state persist across restarts.
- N5 Windows 10/11 (verified), Linux (verified), macOS (untested).

## 5. Implemented vs. not implemented

**Implemented**: all G1–G6; pause/resume/cancel/delete; resume after restart; MD5 verification; URL library; site presets; bilingual UI; per-adapter speed panel.

**Not implemented (future work)**:
- Automatic mirror failover (parameter accepted, not scheduled yet).
- Sites requiring login/Cookies (no Cookie injection UI).
- Non-HTTP protocols (FTP, BitTorrent).
- Strict single-connection link aggregation (needs MPTCP or an aggregation gateway — out of scope).

## 6. Acceptance record (v1.0.0)

| Item | Method | Result |
| --- | --- | --- |
| Parallel adapters | 100 MB file, two Wi-Fi adapters, 8 connections | Traffic on both, aggregate 1.0–2.4 MB/s |
| Data integrity | Three sample ranges (head, middle, tail) compared byte-for-byte with the origin | All identical, stable MD5 |
| Pause | Pause 3 s mid-download | 0 bytes growth, status paused |
| Resume | Continue after pause | status running, speed restored |
| Cancel | Cancel mid-download | status canceled, no spurious error |
| Delete | Remove task | Task list empty |
| Single-adapter baseline | 40 MB overseas source | 1.20 → 1.94 MB/s with chunking |
| Domestic mirror | 40 MB | 2.21 → 2.03 MB/s (server-side limit, no gain) |

## 7. Risks and limitations

- If the host throttles per public IP, several adapters behind one NAT gain nothing (reproduced locally).
- Two Wi-Fi adapters on the same AP share the airtime and uplink.
- Sites that reject `Range` or answer 403/429 fail loudly instead of silently degrading.
- The published online page is UI only; downloads require the local engine.
