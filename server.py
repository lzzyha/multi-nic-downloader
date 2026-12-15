#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Multi-NIC Downloader - local download engine
============================================
Pure standard library (Python 3.8+). No pip install needed.

What it does
------------
* Enumerates the network adapters of this machine (Windows / Linux / macOS).
* Downloads one file through several adapters at the same time:
  the file is split into HTTP Range chunks, every worker thread binds its
  socket to the IP address of a chosen adapter (`source_address`), and the
  chunks are written into one pre-allocated file, then merged in place.
* Weighted worker allocation: faster adapters get more workers and, because
  workers pull chunks from a shared queue, the faster link naturally takes
  more work.
* Live per-adapter speed, resume after pause / crash, size + MD5 verification,
  URL library (history) and persistent settings.

Run:  python server.py  (then open http://127.0.0.1:8777/)
"""

import hashlib
import json
import os
import queue
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.0.0"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
HOST = os.environ.get("MND_HOST", "127.0.0.1")
PORT = int(os.environ.get("MND_PORT", "8777"))
UA_LIST = [
    "curl/8.9.1",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Wget/1.21.4",
]
UA = os.environ.get("MND_UA") or UA_LIST[0]
BLOCK = 128 * 1024

DEFAULT_SETTINGS = {
    "save_dir": os.path.join(os.path.expanduser("~"), "Downloads"),
    "connections": 16,
    "chunk_size": 8 * 1024 * 1024,
    "verify": "size",
    "max_running": 2,
    "speed_test_url": "https://speed.cloudflare.com/__down?bytes=8000000",
}

_lock = threading.Lock()
TASKS = {}
TASKS_ORDER = []


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------
def ensure_dirs():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(os.path.join(DATA_DIR, "state"), exist_ok=True)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def human_name(url, content_disposition=None):
    if content_disposition:
        m = re.search(r"filename\*=UTF-8''([^;]+)", content_disposition, re.I)
        if m:
            try:
                return urllib.parse.unquote(m.group(1)).strip('"')
            except Exception:
                pass
        m = re.search(r'filename="?([^";]+)"?', content_disposition, re.I)
        if m:
            return m.group(1)
    name = os.path.basename(urllib.parse.urlsplit(url).path.rstrip("/"))
    name = urllib.parse.unquote(name)
    if not name:
        name = "download.bin"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return name[:180]


def safe_dir(path):
    path = os.path.expanduser(path or "")
    if not path:
        path = DEFAULT_SETTINGS["save_dir"]
    return os.path.abspath(path)


def free_name(directory, name):
    target = os.path.join(directory, name)
    if not os.path.exists(target):
        return target
    stem, ext = os.path.splitext(name)
    i = 1
    while True:
        cand = os.path.join(directory, "%s (%d)%s" % (stem, i, ext))
        if not os.path.exists(cand):
            return cand
        i += 1


# --------------------------------------------------------------------------
# adapter enumeration
# --------------------------------------------------------------------------
PS_NICS = r"""
$ErrorActionPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
$OutputEncoding = [System.Text.Encoding]::UTF8
$out = New-Object System.Collections.ArrayList
$def = (Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric, ifMetric | Select-Object -First 1).InterfaceIndex
Get-NetAdapter | Where-Object { $_.Status -eq 'Up' } | ForEach-Object {
  $a = $_
  $ips = Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 | Where-Object { $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -ne '127.0.0.1' }
  foreach ($ip in $ips) {
    $speed = 0
    try { $speed = [math]::Round(([double]$a.Speed) / 1e6) } catch { $speed = 0 }
    [void]$out.Add([pscustomobject]@{
      id      = $ip.IPAddress
      name    = $a.Name
      desc    = $a.InterfaceDescription
      ip      = $ip.IPAddress
      prefix  = [int]$ip.PrefixLength
      link    = $speed
      mac     = $a.MacAddress
      virtual = ($a.InterfaceDescription -match 'VMware|VirtualBox|Hyper-V|Loopback|TAP|VPN|aTrust|ZeroTier|Tailscale')
      default = ([int]$a.ifIndex -eq [int]$def)
    })
  }
}
$out | ConvertTo-Json -Compress -Depth 4
"""


def list_nics():
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_NICS],
                capture_output=True, text=True, timeout=40,
                encoding="utf-8", errors="ignore")
            raw = (r.stdout or "").strip()
            data = json.loads(raw) if raw else []
            if isinstance(data, dict):
                data = [data]
            nics = []
            for n in data:
                nics.append({
                    "id": n.get("id"),
                    "name": n.get("name"),
                    "desc": n.get("desc"),
                    "ip": n.get("ip"),
                    "prefix": n.get("prefix"),
                    "link_mbps": n.get("link") or 0,
                    "mac": n.get("mac"),
                    "virtual": bool(n.get("virtual")),
                    "default": bool(n.get("default")),
                })
            return nics
        except Exception as exc:
            return [{"id": "error", "name": "adapter query failed",
                     "desc": str(exc), "ip": "0.0.0.0", "link_mbps": 0,
                     "virtual": False, "default": False}]
    # linux / macOS
    nics = []
    try:
        if sys.platform.startswith("linux"):
            out = subprocess.run(["ip", "-o", "-4", "addr", "show"],
                                 capture_output=True, text=True, timeout=10).stdout
            for line in out.splitlines():
                m = re.match(r"\d+:\s+(\S+)\s+inet\s+([\d.]+)/(\d+)", line)
                if m and m.group(2) != "127.0.0.1":
                    nics.append({"id": m.group(2), "name": m.group(1), "desc": m.group(1),
                                 "ip": m.group(2), "prefix": int(m.group(3)),
                                 "link_mbps": 0, "mac": "", "virtual": False,
                                 "default": m.group(1) != "lo"})
        else:
            out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=10).stdout
            cur = None
            for line in out.splitlines():
                m = re.match(r"^(\w+):", line)
                if m:
                    cur = m.group(1)
                m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", line)
                if m and cur and m.group(1) != "127.0.0.1":
                    nics.append({"id": m.group(1), "name": cur, "desc": cur,
                                 "ip": m.group(1), "prefix": 24, "link_mbps": 0,
                                 "mac": "", "virtual": cur.startswith("utun"),
                                 "default": cur in ("en0", "eth0")})
    except Exception:
        pass
    return nics


# --------------------------------------------------------------------------
# HTTP plumbing
# --------------------------------------------------------------------------
def _connect(url, ip=None, timeout=30):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise ValueError("only http/https is supported")
    host = p.hostname
    port = p.port
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    source = (ip, 0) if ip else None
    if p.scheme == "https":
        ctx = ssl.create_default_context()
        try:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                               context=ctx, source_address=source)
        except TypeError:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                               context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout,
                                          source_address=source)
    return conn, path


def open_request(url, ip=None, timeout=30, headers=None, method="GET", ua=None):
    conn, path = _connect(url, ip, timeout)
    h = {"User-Agent": ua or UA, "Accept": "*/*", "Accept-Encoding": "identity"}
    if headers:
        h.update(headers)
    conn.request(method, path, headers=h)
    return conn, conn.getresponse()


LINK_DOWN_CODES = ("10049", "10050", "10051", "10064", "10065")


def link_is_down(exc):
    """True when the socket error means the adapter lost its address or route."""
    msg = str(exc)
    return any(code in msg for code in LINK_DOWN_CODES)


def fallback_nics(nics, limit=2):
    """Adapters to use when the requested names are gone: prefer Wi-Fi over wired."""
    pool = [n for n in nics
            if not n.get("virtual") and n.get("id") not in (None, "", "error")]
    wifi = [n for n in pool if str(n.get("name", "")).lower().startswith("wlan")]
    return (wifi or pool)[:limit]


def resolve_target(url, ip=None, timeout=25):
    """Follow redirects and read the real size / range support / file name.

    Different file hosts accept different User-Agents (some mirrors reject
    browser UAs, some CDNs reject curl), so the UA list is tried in order.
    """
    last_error = "probe failed"
    for ua in UA_LIST:
        seen = 0
        cur = url
        while seen < 6:
            conn = None
            try:
                conn, resp = open_request(cur, ip, timeout, {"Range": "bytes=0-0"}, ua=ua)
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.getheader("Location")
                    conn.close()
                    if not loc:
                        break
                    cur = urllib.parse.urljoin(cur, loc)
                    seen += 1
                    continue
                if resp.status not in (200, 206):
                    last_error = "HTTP %s from server" % resp.status
                    resp.close()
                    conn.close()
                    break
                total = None
                ranged = False
                cr = resp.getheader("Content-Range") or ""
                m = re.match(r"bytes\s+\d+-\d+/(\d+|\*)", cr)
                if m and m.group(1) != "*":
                    total = int(m.group(1))
                    ranged = True
                elif resp.status == 206:
                    ranged = True
                if total is None:
                    cl = resp.getheader("Content-Length")
                    if cl and cl.isdigit():
                        total = int(cl)
                name = human_name(cur, resp.getheader("Content-Disposition"))
                ctype = resp.getheader("Content-Type")
                resp.close()
                conn.close()
                return {"ok": True, "url": cur, "size": total, "ranges": ranged,
                        "filename": name, "content_type": ctype, "ua": ua}
            except Exception as exc:
                last_error = str(exc)
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
                break
    return {"ok": False, "url": url, "error": last_error}


# --------------------------------------------------------------------------
# task
# --------------------------------------------------------------------------
class Chunk(object):
    __slots__ = ("index", "start", "end", "got", "done", "claimed", "nic", "owner")

    def __init__(self, index, start, end):
        self.index = index
        self.start = start
        self.end = end          # inclusive
        self.got = 0
        self.done = False
        self.claimed = False
        self.nic = None
        self.owner = None       # adapter id this chunk is scheduled on (fairness)

    @property
    def length(self):
        return self.end - self.start + 1


class Task(object):
    def __init__(self, url, save_dir, nics, connections, chunk_size,
                 verify="size", expected_md5="", name=None, mirrors=None):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.final_url = url
        self.ua = UA
        self.mirrors = mirrors or []
        self.save_dir = save_dir
        self.requested_name = name
        self.filename = name or human_name(url)
        self.path = None
        self.part_path = None
        self.size = 0
        self.chunks = []
        self.nics = nics
        self.nic_bytes = {n["id"]: 0 for n in nics}
        self.nic_speed = {n["id"]: 0.0 for n in nics}
        self.nic_conns = {}
        self.connections = max(1, int(connections))
        self.chunk_size = max(1, int(chunk_size))
        self.verify_mode = verify
        self.expected_md5 = (expected_md5 or "").lower().strip()
        self.md5 = ""
        self.status = "queued"      # queued/running/paused/verifying/done/error/canceled
        self.error = ""
        self.total_bytes = 0
        self.speed = 0.0
        self.speed_history = []
        self.created_at = time.time()
        self.started_at = None
        self.finished_at = None
        self.lock = threading.RLock()
        self.pause_flag = threading.Event()
        self.stop_flag = threading.Event()
        self.workers = []
        self.extra_workers = {}   # adapter id -> extra worker threads added at runtime
        self.dead_nics = set()    # adapters that vanished mid-download
        self.sampler = None

    # -- public snapshot ---------------------------------------------------
    def snapshot(self):
        with self.lock:
            chunks = len(self.chunks)
            done = sum(1 for c in self.chunks if c.done)
            pct = (self.total_bytes / self.size * 100.0) if self.size else 0.0
            return {
                "id": self.id,
                "url": self.url,
                "final_url": self.final_url,
                "name": self.filename,
                "path": self.path or self.part_path,
                "save_dir": self.save_dir,
                "size": self.size,
                "downloaded": self.total_bytes,
                "percent": round(min(pct, 100.0), 2),
                "status": self.status,
                "error": self.error,
                "speed": round(self.speed, 2),
                "speed_history": self.speed_history[-40:],
                "nics": [{"id": n["id"], "name": n["name"], "ip": n["ip"],
                          "bytes": self.nic_bytes.get(n["id"], 0),
                          "speed": round(self.nic_speed.get(n["id"], 0.0), 2),
                          "conns": self.nic_conns.get(n["id"], 0)} for n in self.nics],
                "chunks_total": chunks,
                "chunks_done": done,
                "connections": self.connections,
                "chunk_size": self.chunk_size,
                "verify": self.verify_mode,
                "md5": self.md5,
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "elapsed": round((self.finished_at or time.time()) - (self.started_at or self.created_at), 1)
                           if self.started_at else 0,
            }

    # -- plan --------------------------------------------------------------
    def plan(self):
        info = resolve_target(self.url, self.nics[0]["ip"] if self.nics else None)
        if not info.get("ok"):
            self.status = "error"
            self.error = info.get("error") or "probe failed"
            return False
        self.final_url = info["url"]
        self.ua = info.get("ua") or self.ua
        self.size = info.get("size") or 0
        if self.requested_name:
            self.filename = self.requested_name
        else:
            self.filename = info.get("filename") or self.filename
        if not self.size:
            self.status = "error"
            self.error = "server did not report a file size (stream download is not supported yet)"
            return False
        if not info.get("ranges"):
            self.status = "error"
            self.error = "server does not support HTTP Range, multi-part download impossible"
            return False
        os.makedirs(self.save_dir, exist_ok=True)
        # Reserve <name>.part atomically so two tasks with the same file name
        # can never fight over one target path.
        stem, ext = os.path.splitext(self.filename)
        idx = 0
        while True:
            cand_name = self.filename if idx == 0 else "%s (%d)%s" % (stem, idx, ext)
            cand = os.path.join(self.save_dir, cand_name)
            part = cand + ".part"
            try:
                with open(part, "xb") as fh:
                    fh.truncate(self.size)
                self.path, self.part_path = cand, part
                break
            except FileExistsError:
                idx += 1
                if idx > 999:
                    raise IOError("cannot reserve a file name in %s" % self.save_dir)
            except OSError:
                idx += 1
                if idx > 999:
                    raise
        # chunk size: keep the number of chunks sane
        cs = self.chunk_size
        while self.size / cs > 6000:
            cs *= 2
        # enough chunks so that every adapter gets a share even for small files
        min_chunks = max(8, 4 * max(1, self.connections))
        while self.size / cs < min_chunks and cs > 262144:
            cs //= 2
        self.chunk_size = cs
        n = (self.size + cs - 1) // cs
        self.chunks = []
        for i in range(n):
            start = i * cs
            end = min(start + cs - 1, self.size - 1)
            self.chunks.append(Chunk(i, start, end))
        with open(self.part_path, "r+b") as f:
            f.truncate(self.size)
        # worker weights: measured ratio if we have one, otherwise equal
        weights = []
        for nic in self.nics:
            weights.append(max(0.15, float(nic.get("weight") or 1.0)))
        total_w = sum(weights) or 1.0
        alloc = []
        for nic, w in zip(self.nics, weights):
            k = max(1, int(round(self.connections * w / total_w)))
            alloc.append((nic, k))
        # fix rounding so that the sum matches the requested connection count
        diff = self.connections - sum(k for _, k in alloc)
        i = 0
        while diff > 0:
            alloc[i % len(alloc)] = (alloc[i % len(alloc)][0], alloc[i % len(alloc)][1] + 1)
            diff -= 1
            i += 1
        while diff < 0:
            nic, k = alloc[i % len(alloc)]
            if k > 1:
                alloc[i % len(alloc)] = (nic, k - 1)
                diff += 1
            i += 1
        self.nic_conns = {nic["id"]: k for nic, k in alloc}
        # No static chunk ownership: workers pull from one shared queue, so a
        # faster adapter keeps grabbing new chunks while a slow one is still
        # busy with the previous one. Speed decides the share, not the plan.
        return True

    # -- workers -----------------------------------------------------------
    def _next_chunk(self, nic):
        # shared pull queue: whoever finishes first takes the next chunk, so
        # the fastest adapter naturally does the most work
        with self.lock:
            for c in self.chunks:
                if not c.done and not c.claimed:
                    c.claimed = True
                    return c
        return None

    def _download_chunk(self, chunk, nic):
        attempts = 0
        while attempts < 6:
            if self.stop_flag.is_set() or self.pause_flag.is_set():
                return False
            try:
                start = chunk.start + chunk.got
                remaining = chunk.end - start + 1
                if remaining <= 0:
                    chunk.done = True
                    return True
                conn, resp = open_request(self.final_url, nic["ip"], 30,
                                          {"Range": "bytes=%d-%d" % (start, chunk.end)},
                                          ua=self.ua)
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.getheader("Location")
                    conn.close()
                    if loc:
                        self.final_url = urllib.parse.urljoin(self.final_url, loc)
                    attempts += 1
                    continue
                if resp.status != 206:
                    conn.close()
                    raise IOError("HTTP %s (range rejected)" % resp.status)
                chunk.nic = nic["id"]
                with open(self.part_path, "r+b") as f:
                    f.seek(start)
                    while remaining > 0:
                        if self.stop_flag.is_set() or self.pause_flag.is_set():
                            conn.close()
                            return False
                        data = resp.read(min(BLOCK, remaining))
                        if not data:
                            break
                        f.write(data)
                        got = len(data)
                        remaining -= got
                        with self.lock:
                            chunk.got += got
                            self.total_bytes += got
                            self.nic_bytes[nic["id"]] = self.nic_bytes.get(nic["id"], 0) + got
                conn.close()
                if chunk.got >= chunk.length:
                    chunk.done = True
                    return True
                attempts += 1
            except Exception as exc:
                attempts += 1
                self.error = str(exc)
                if link_is_down(exc):
                    # adapter unplugged / lost its IP: do not burn retries on it
                    with self.lock:
                        self.dead_nics.add(nic["id"])
                    return False
                time.sleep(min(1.5 * attempts, 8))
        return False

    def _worker(self, nic):
        misses = 0
        while not self.stop_flag.is_set() and not self.pause_flag.is_set():
            if nic["id"] in self.dead_nics:
                return
            chunk = self._next_chunk(nic)
            if chunk is None:
                return
            ok = self._download_chunk(chunk, nic)
            if ok:
                misses = 0
                continue
            with self.lock:
                chunk.claimed = False
            if self.stop_flag.is_set() or self.pause_flag.is_set():
                return
            if nic["id"] in self.dead_nics:
                return
            misses += 1
            if misses >= 3:
                # this adapter cannot reach the host; let the others finish
                return

    def _sample(self):
        last_total = 0
        last_nic = dict(self.nic_bytes)
        while not self.stop_flag.is_set():
            time.sleep(1.0)
            with self.lock:
                cur_total = self.total_bytes
                cur_nic = dict(self.nic_bytes)
            self.speed = (cur_total - last_total) / 1048576.0
            for k, v in cur_nic.items():
                self.nic_speed[k] = (v - last_nic.get(k, 0)) / 1048576.0
            last_total = cur_total
            last_nic = cur_nic
            self.speed_history.append(round(self.speed, 2))
            if len(self.speed_history) > 120:
                del self.speed_history[:60]
            self._rebalance()

    def _rebalance(self):
        """Hand extra workers to the fastest adapter so it pulls more work."""
        if self.status != "running" or self.stop_flag.is_set() or self.pause_flag.is_set():
            return
        if len(self.nics) < 2:
            return
        speeds = {k: v for k, v in self.nic_speed.items() if v > 0.05}
        if len(speeds) < 2:
            return
        fastest = max(speeds, key=speeds.get)
        slowest = min(speeds.values())
        if speeds[fastest] < slowest * 1.8:
            return
        cap = max(2, int(self.connections * 0.4))
        with self.lock:
            if self.extra_workers.get(fastest, 0) >= cap:
                return
            nic = next((n for n in self.nics if n["id"] == fastest), None)
            if nic is None:
                return
            t = threading.Thread(target=self._worker, args=(nic,), daemon=True)
            self.extra_workers[fastest] = self.extra_workers.get(fastest, 0) + 1
            self.workers.append(t)
        t.start()

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        if self.status in ("running", "verifying", "done"):
            return
        if not self.chunks:
            if getattr(self, "_planning", False):
                return
            # probing can block for a while, never do it on the scheduler thread
            self._planning = True
            threading.Thread(target=self._plan_then_spawn, daemon=True).start()
            return
        self._spawn()

    def _plan_then_spawn(self):
        try:
            ok = self.plan()
        except Exception as exc:
            self.error = str(exc)
            ok = False
        self._planning = False
        if not ok:
            self._finish_error()
            return
        self._save_state()
        self._spawn()

    def _spawn(self):
        if not self.nic_conns and self.nics:
            per = max(1, self.connections // len(self.nics))
            self.nic_conns = {n["id"]: per for n in self.nics}
        self.extra_workers = {}
        with self.lock:
            self.pause_flag.clear()
            self.stop_flag.clear()
            self.status = "running"
            self.started_at = self.started_at or time.time()
        if not (self.sampler and self.sampler.is_alive()):
            self.sampler = threading.Thread(target=self._sample, daemon=True)
            self.sampler.start()
        self.workers = []
        for nic in self.nics:
            for _ in range(self.nic_conns.get(nic["id"], 1)):
                t = threading.Thread(target=self._worker, args=(nic,), daemon=True)
                self.workers.append(t)
                t.start()
        threading.Thread(target=self._supervise, daemon=True).start()

    def _supervise(self):
        while any(t.is_alive() for t in self.workers):
            time.sleep(0.4)
        self.stop_flag.set()
        with self.lock:
            left = [c for c in self.chunks if not c.done]
        if self.status in ("canceled", "paused"):
            return
        if left:
            self.status = "error"
            self.error = self.error or "some chunks failed after retries"
            self._finish_error()
            return
        self.status = "verifying"
        self._verify()

    def _verify(self):
        try:
            actual = os.path.getsize(self.part_path)
            if actual != self.size:
                raise IOError("size mismatch: %s != %s" % (actual, self.size))
            if self.verify_mode == "md5" or self.expected_md5:
                h = hashlib.md5()
                with open(self.part_path, "rb") as f:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(block)
                self.md5 = h.hexdigest()
                if self.expected_md5 and self.md5 != self.expected_md5:
                    raise IOError("MD5 mismatch: %s != %s" % (self.md5, self.expected_md5))
            if os.path.exists(self.path):
                # never delete an unrelated file: give ours a fresh name
                self.path = free_name(self.save_dir, os.path.basename(self.path))
            # Windows loves to keep a fresh, large file locked for a second
            # (Defender / indexer); retry before giving up.
            renamed = False
            for _ in range(10):
                try:
                    os.replace(self.part_path, self.path)
                    renamed = True
                    break
                except Exception:
                    time.sleep(0.4)
            if not renamed:
                shutil.move(self.part_path, self.path)
            self.error = ""
            self.status = "done"
            self.finished_at = time.time()
            self.speed = 0
            self.nic_speed = {k: 0 for k in self.nic_speed}
            self._save_state()
        except Exception as exc:
            self.status = "error"
            self.error = str(exc)
            self._finish_error()

    def _finish_error(self):
        self.finished_at = time.time()
        self.speed = 0
        self.nic_speed = {k: 0 for k in self.nic_speed}
        self._save_state()

    def pause(self):
        if self.status != "running":
            return
        self.pause_flag.set()
        self.status = "paused"
        self.speed = 0.0
        self.nic_speed = {k: 0.0 for k in self.nic_speed}
        self._save_state()

    def _refresh_nics(self):
        """Re-resolve adapters by name: a replugged or re-addressed NIC keeps working."""
        live = {}
        for n in list_nics():
            if n.get("id") and n["id"] != "error" and n.get("name"):
                live[n["name"]] = n
        refreshed = []
        for old in self.nics:
            cur = live.get(old.get("name"))
            if cur is None:
                continue
            cur["weight"] = old.get("weight", 1.0)
            refreshed.append(cur)
        if not refreshed:
            refreshed = fallback_nics(list(live.values()), limit=1)
        old_bytes = dict(self.nic_bytes)
        self.nics = refreshed
        self.nic_bytes = {n["id"]: old_bytes.get(n["id"], 0) for n in self.nics}
        self.nic_speed = {n["id"]: 0.0 for n in self.nics}
        self.nic_conns = {}
        return bool(refreshed)

    def resume(self):
        if self.status in ("paused", "error", "canceled"):
            with self.lock:
                for c in self.chunks:
                    c.claimed = False
                self.dead_nics.clear()
                self.extra_workers = {}
                self.status = "queued"
            self._refresh_nics()
            self.start()

    def cancel(self):
        self.stop_flag.set()
        self.pause_flag.clear()
        self.status = "canceled"
        self._save_state()

    # -- persistence -------------------------------------------------------
    def state(self):
        with self.lock:
            return {
                "id": self.id, "url": self.url, "final_url": self.final_url,
                "name": self.filename, "path": self.path,
                "part_path": self.part_path, "save_dir": self.save_dir,
                "size": self.size, "downloaded": self.total_bytes,
                "status": self.status, "error": self.error, "md5": self.md5,
                "verify": self.verify_mode, "expected_md5": self.expected_md5,
                "connections": self.connections, "chunk_size": self.chunk_size,
                "created_at": self.created_at, "started_at": self.started_at,
                "finished_at": self.finished_at,
                "nics": [{"id": n["id"], "name": n["name"], "ip": n["ip"]} for n in self.nics],
                "chunks": [{"i": c.index, "start": c.start, "end": c.end,
                            "got": c.got, "done": c.done, "nic": c.nic} for c in self.chunks],
            }

    def _save_state(self):
        try:
            ensure_dirs()
            save_json(os.path.join(DATA_DIR, "state", self.id + ".json"), self.state())
        except Exception:
            pass


def repair_finished():
    """Rename .part files whose task already finished but never got renamed."""
    folder = os.path.join(DATA_DIR, "state")
    if not os.path.isdir(folder):
        return
    for fn in os.listdir(folder):
        if not fn.endswith(".json"):
            continue
        st = load_json(os.path.join(folder, fn), None)
        if not st or st.get("status") != "done":
            continue
        part, path = st.get("part_path"), st.get("path")
        if not part or not path or not os.path.exists(part):
            continue
        if os.path.exists(path) and os.path.getsize(path) == os.path.getsize(part):
            continue
        for _ in range(10):
            try:
                os.replace(part, path)
                break
            except Exception:
                time.sleep(0.3)


def reveal_path(path):
    try:
        if not path or not os.path.exists(path):
            return {"ok": False, "error": "file not found"}
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
        return {"ok": True}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def restore_tasks():
    folder = os.path.join(DATA_DIR, "state")
    if not os.path.isdir(folder):
        return
    for fn in sorted(os.listdir(folder)):
        if not fn.endswith(".json"):
            continue
        st = load_json(os.path.join(folder, fn), None)
        if not st or st.get("status") not in ("running", "queued", "verifying", "paused"):
            continue
        try:
            t = Task(st["url"], st["save_dir"], st["nics"], st["connections"],
                     st["chunk_size"], st.get("verify", "size"),
                     st.get("expected_md5", ""), st.get("name"))
            t.id = st["id"]
            t.final_url = st.get("final_url") or st["url"]
            t.size = st.get("size") or 0
            t.path = st.get("path")
            t.part_path = st.get("part_path")
            t.status = "paused"
            t.created_at = st.get("created_at") or time.time()
            for c in st.get("chunks") or []:
                ch = Chunk(c["i"], c["start"], c["end"])
                ch.got = c.get("got", 0)
                ch.done = c.get("done", False)
                ch.nic = c.get("nic")
                t.chunks.append(ch)
            if t.chunks and t.nics:
                for ch in t.chunks:
                    ch.owner = t.nics[ch.index % len(t.nics)]["id"]
            t.total_bytes = sum(c.got for c in t.chunks)
            if t.part_path and os.path.exists(t.part_path):
                TASKS[t.id] = t
                TASKS_ORDER.append(t.id)
        except Exception:
            continue


# --------------------------------------------------------------------------
# scheduler
# --------------------------------------------------------------------------
class Scheduler(threading.Thread):
    daemon = True

    def run(self):
        while True:
            try:
                with _lock:
                    running = sum(1 for t in TASKS.values() if t.status in ("running", "verifying"))
                    slots = int(settings().get("max_running", 2)) - running
                if slots > 0:
                    for tid in TASKS_ORDER:
                        if slots <= 0:
                            break
                        t = TASKS.get(tid)
                        if t and t.status == "queued":
                            slots -= 1
                            t.start()
            except Exception:
                pass
            time.sleep(0.6)


# --------------------------------------------------------------------------
# settings / history
# --------------------------------------------------------------------------
def settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(load_json(os.path.join(DATA_DIR, "settings.json"), {}))
    return s


def history():
    return load_json(os.path.join(DATA_DIR, "history.json"), [])


def add_history(entry):
    items = history()
    for it in items:
        if it.get("url") == entry.get("url"):
            it.update(entry)
            it["added_at"] = it.get("added_at") or time.time()
            save_json(os.path.join(DATA_DIR, "history.json"), items)
            return items
    entry["added_at"] = time.time()
    items.insert(0, entry)
    save_json(os.path.join(DATA_DIR, "history.json"), items[:500])
    return items


# --------------------------------------------------------------------------
# native folder picker
# --------------------------------------------------------------------------
PS_FOLDER = r"""
Add-Type -AssemblyName System.Windows.Forms
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = 'Choose the download folder'
$d.ShowNewFolderButton = $true
if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }
"""


def list_places():
    home = os.path.expanduser("~")
    cands = [("home", home), ("downloads", os.path.join(home, "Downloads")),
             ("desktop", os.path.join(home, "Desktop")),
             ("documents", os.path.join(home, "Documents"))]
    out = []
    for key, path in cands:
        if os.path.isdir(path):
            out.append({"key": key, "name": os.path.basename(path.rstrip("\\/")) or path,
                        "path": path})
    if os.name != "nt":
        for root in ("/mnt", "/Volumes"):
            if os.path.isdir(root):
                out.append({"key": "volumes", "name": root, "path": root})
    return out


def list_dir(path):
    """Folder browser for the UI (works even when the engine has no desktop)."""
    try:
        if not path:
            roots = []
            if os.name == "nt":
                for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                    root = letter + ":\\"
                    if os.path.exists(root):
                        roots.append({"name": root, "path": root})
            else:
                roots = [{"name": "/", "path": "/"},
                         {"name": os.path.expanduser("~"), "path": os.path.expanduser("~")}]
            return {"ok": True, "path": "", "parent": "", "dirs": roots}
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.isdir(path):
            return {"ok": False, "error": "not a directory: " + path}
        dirs = []
        try:
            for name in sorted(os.listdir(path), key=lambda s: s.lower()):
                full = os.path.join(path, name)
                try:
                    if os.path.isdir(full):
                        dirs.append({"name": name, "path": full})
                except OSError:
                    continue
        except PermissionError:
            return {"ok": False, "error": "permission denied: " + path}
        parent = os.path.dirname(path.rstrip("\\/")) or path
        if parent == path:
            parent = ""
        return {"ok": True, "path": path, "parent": parent, "dirs": dirs[:800]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def pick_folder():
    try:
        if os.name == "nt":
            r = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", PS_FOLDER],
                capture_output=True, text=True, encoding="utf-8",
                errors="ignore", timeout=300)
            path = (r.stdout or "").strip()
            return {"ok": bool(path), "path": path} if path else {"ok": False, "error": "canceled"}
        import tkinter
        from tkinter import filedialog
        root = tkinter.Tk()
        root.withdraw()
        path = filedialog.askdirectory()
        root.destroy()
        return {"ok": bool(path), "path": path} if path else {"ok": False, "error": "canceled"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


# --------------------------------------------------------------------------
# speed measurement
# --------------------------------------------------------------------------
def measure_nics(nic_ids, url=None, seconds=6):
    url = url or settings().get("speed_test_url")
    result = {}

    def one(nic):
        ip = nic["ip"]
        got = 0
        t0 = time.time()
        try:
            conn, resp = open_request(url, ip, timeout=seconds + 4,
                                      headers={"Range": "bytes=0-4194303"})
            while time.time() - t0 < seconds:
                data = resp.read(65536)
                if not data:
                    break
                got += len(data)
            conn.close()
        except Exception as exc:
            result[ip] = {"ok": False, "error": str(exc), "mbps": 0}
            return
        dt = max(0.2, time.time() - t0)
        result[ip] = {"ok": True, "mbps": round(got / dt / 1048576.0, 2), "bytes": got}

    nics = {n["ip"]: n for n in list_nics()}
    threads = []
    for nid in nic_ids:
        nic = next((n for n in nics.values() if n["id"] == nid or n["ip"] == nid), None)
        if nic:
            th = threading.Thread(target=one, args=(nic,), daemon=True)
            th.start()
            threads.append(th)
    for th in threads:
        th.join(timeout=seconds + 8)
    return result


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "MultiNicDownloader/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # helpers ---------------------------------------------------------
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _file(self, path):
        if not os.path.exists(path):
            self._json({"ok": False, "error": "not found"}, 404)
            return
        ext = os.path.splitext(path)[1].lower()
        ctype = {".html": "text/html; charset=utf-8", ".css": "text/css",
                 ".js": "application/javascript", ".png": "image/png",
                 ".svg": "image/svg+xml", ".ico": "image/x-icon"}.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        self.wfile.write(data)

    # routing ---------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._file(os.path.join(BASE_DIR, "index.html"))
            return
        if path == "/api/env":
            nics = list_nics()
            self._json({"ok": True, "version": VERSION, "os": sys.platform,
                        "platform": os.name, "nics": nics,
                        "settings": settings(), "host": HOST, "port": PORT,
                        "save_dir": settings()["save_dir"]})
            return
        if path == "/api/places":
            self._json({"ok": True, "places": list_places()})
            return
        if path.startswith("/api/list-dir"):
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            self._json(list_dir((qs.get("path") or [""])[0]))
            return
        if path == "/api/tasks":
            self._json({"ok": True, "tasks": [TASKS[t].snapshot() for t in TASKS_ORDER if t in TASKS]})
            return
        if path == "/api/history":
            self._json({"ok": True, "items": history()})
            return
        if path == "/api/settings":
            self._json({"ok": True, "settings": settings()})
            return
        if path == "/api/ping":
            self._json({"ok": True, "version": VERSION})
            return
        self._json({"ok": False, "error": "unknown endpoint"}, 404)

    def do_DELETE(self):
        path = urllib.parse.urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[1] == "tasks":
            tid = parts[2]
            t = TASKS.get(tid)
            if t:
                t.stop_flag.set()
                with _lock:
                    TASKS.pop(tid, None)
                    if tid in TASKS_ORDER:
                        TASKS_ORDER.remove(tid)
                try:
                    os.remove(os.path.join(DATA_DIR, "state", tid + ".json"))
                except Exception:
                    pass
            self._json({"ok": True})
            return
        if len(parts) == 3 and parts[1] == "history":
            try:
                idx = int(parts[2])
            except ValueError:
                self._json({"ok": False, "error": "bad index"}, 400)
                return
            items = history()
            if 0 <= idx < len(items):
                items.pop(idx)
                save_json(os.path.join(DATA_DIR, "history.json"), items)
            self._json({"ok": True, "items": items})
            return
        self._json({"ok": False, "error": "unknown endpoint"}, 404)

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = self._body()

        if path == "/api/probe":
            url = (body.get("url") or "").strip()
            if not url:
                self._json({"ok": False, "error": "url required"}, 400)
                return
            ip = (body.get("nic") or "").strip() or None
            self._json(resolve_target(url, ip))
            return

        if path == "/api/measure":
            ids = body.get("nics") or []
            url = (body.get("url") or "").strip() or None
            self._json({"ok": True, "result": measure_nics(ids, url)})
            return

        if path == "/api/mkdir":
            base = (body.get("path") or "").strip()
            name = (body.get("name") or "").strip()
            if not name:
                self._json({"ok": False, "error": "name required"}, 400)
                return
            try:
                target = os.path.join(base or settings()["save_dir"], name)
                os.makedirs(target, exist_ok=True)
                self._json({"ok": True, "path": os.path.abspath(target)})
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)})
            return

        if path == "/api/pick-dir":
            self._json(pick_folder())
            return

        if path == "/api/reveal":
            self._json(reveal_path((body.get("path") or "").strip()))
            return

        if path == "/api/tasks":
            urls = body.get("urls") or ([body["url"]] if body.get("url") else [])
            urls = [u.strip() for u in urls if u and u.strip()]
            if not urls:
                self._json({"ok": False, "error": "no url"}, 400)
                return
            all_nics = list_nics()
            wanted = body.get("nics") or []
            nics = [n for n in all_nics if n["id"] in wanted] or fallback_nics(all_nics)
            if not nics:
                self._json({"ok": False, "error": "no usable adapter"}, 400)
                return
            weights = body.get("weights") or {}
            for n in nics:
                n["weight"] = float(weights.get(n["id"], 1.0)) or 1.0
            save_dir = safe_dir(body.get("save_dir") or settings()["save_dir"])
            conns = int(body.get("connections") or settings()["connections"])
            chunk = int(body.get("chunk_size") or settings()["chunk_size"])
            verify = body.get("verify") or "size"
            expected = body.get("expected_md5") or ""
            mirrors = body.get("mirrors") or []
            created = []
            for u in urls:
                t = Task(u, save_dir, nics, conns, chunk, verify, expected,
                         body.get("name"), mirrors)
                with _lock:
                    TASKS[t.id] = t
                    TASKS_ORDER.append(t.id)
                t._save_state()
                created.append(t.id)
                add_history({"url": u, "name": body.get("name") or human_name(u),
                             "size": None, "note": body.get("note") or ""})
            self._json({"ok": True, "ids": created})
            return

        if path.startswith("/api/tasks/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) == 4:
                tid, action = parts[2], parts[3]
                t = TASKS.get(tid)
                if not t:
                    self._json({"ok": False, "error": "task not found"}, 404)
                    return
                if action == "pause":
                    t.pause()
                elif action == "resume":
                    t.resume()
                elif action == "cancel":
                    t.cancel()
                self._json({"ok": True, "task": t.snapshot()})
                return

        if path == "/api/history":
            item = {"url": (body.get("url") or "").strip(),
                    "name": body.get("name") or "",
                    "note": body.get("note") or "",
                    "size": body.get("size")}
            if not item["url"]:
                self._json({"ok": False, "error": "url required"}, 400)
                return
            if not item["name"]:
                item["name"] = human_name(item["url"])
            self._json({"ok": True, "items": add_history(item)})
            return

        if path == "/api/settings":
            s = settings()
            s.update(body or {})
            save_json(os.path.join(DATA_DIR, "settings.json"), s)
            self._json({"ok": True, "settings": s})
            return

        self._json({"ok": False, "error": "unknown endpoint"}, 404)


def main():
    ensure_dirs()
    repair_finished()
    restore_tasks()
    Scheduler().start()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpd.daemon_threads = True
    print("Multi-NIC Downloader %s" % VERSION)
    print("UI  : http://%s:%d/" % (HOST, PORT))
    print("API : http://%s:%d/api/env" % (HOST, PORT))
    print("Press Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
