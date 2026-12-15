#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MCP (stdio) server for the local Multi-NIC Downloader engine.

Speaks JSON-RPC 2.0 over stdin/stdout, newline delimited, stdlib only.
Any MCP capable client (Claude Desktop / Claude Code / Cursor / Trae ...)
can call these tools:

    mnd_nics      list adapters and the default selection
    mnd_probe     HEAD/Range probe a URL
    mnd_download  submit a download and wait for it
    mnd_tasks     list current tasks
    mnd_task      one task's detail
    mnd_control   pause / resume / cancel a task

The engine is started on demand on 127.0.0.1:8777.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("MND_API", "http://127.0.0.1:8777").rstrip("/")
ENGINE_DIR = os.environ.get("MND_ENGINE", r"E:\03_Click_XUAN\multi-nic-downloader")
DEFAULT_NICS = ["WLAN 2", "WLAN 3", "WLAN 5"]
PROTOCOL = "2024-11-05"


# --------------------------------------------------------------------------
# engine access
# --------------------------------------------------------------------------
def call(path, method="GET", body=None, timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _engine_lock(timeout=90):
    """Cross-process lock so several clients never spawn several engines at once."""
    path = os.path.join(ENGINE_DIR, "data", "engine.lock")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = open(path, "a+b")
    except Exception:
        return None
    if os.name == "nt":
        import msvcrt
        end = time.time() + timeout
        while True:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return fh
            except OSError:
                if time.time() > end:
                    fh.close()
                    return None
                time.sleep(0.2)
    try:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    except Exception:
        pass
    return fh


def _engine_unlock(fh):
    if not fh:
        return
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        fh.close()
    except Exception:
        pass


def ensure_engine():
    try:
        call("/api/ping", timeout=3)
        return
    except Exception:
        pass
    lock = _engine_lock()
    try:
        try:
            call("/api/ping", timeout=2)
            return  # another client started it while we were waiting
        except Exception:
            pass
        script = os.path.join(ENGINE_DIR, "server.py")
        if not os.path.exists(script):
            raise RuntimeError("engine not found: %s (set MND_ENGINE)" % script)
        flags = 0x08000000 if os.name == "nt" else 0
        subprocess.Popen([sys.executable, script], cwd=ENGINE_DIR,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
        for _ in range(40):
            time.sleep(0.5)
            try:
                call("/api/ping", timeout=2)
                return
            except Exception:
                continue
        raise RuntimeError("engine failed to start on %s" % API)
    finally:
        _engine_unlock(lock)


ACTIVE_STATES = ("queued", "running", "verifying", "paused")


def find_active(url, save_dir=None):
    try:
        tasks = call("/api/tasks", timeout=10).get("tasks") or []
    except Exception:
        return None
    want = os.path.normcase(os.path.abspath(save_dir)) if save_dir else None
    for t in tasks:
        if t.get("url") != url or t.get("status") not in ACTIVE_STATES:
            continue
        if want and t.get("save_dir"):
            if os.path.normcase(os.path.abspath(t["save_dir"])) != want:
                continue
        return t
    return None


def pick_nics(env, wanted=None):
    nics = env.get("nics") or []
    wanted = wanted or DEFAULT_NICS
    chosen = []
    for name in wanted:
        for n in nics:
            if n.get("name", "").strip().lower() == str(name).strip().lower():
                chosen.append(n)
                break
    if not chosen:
        chosen = [n for n in nics if not n.get("virtual")][:2]
    return chosen


# --------------------------------------------------------------------------
# tools
# --------------------------------------------------------------------------
def tool_nics(_args):
    ensure_engine()
    env = call("/api/env")
    return {
        "nics": [{"name": n["name"], "ip": n["ip"], "link_mbps": n.get("link_mbps"),
                  "default": n.get("default"), "virtual": n.get("virtual")}
                 for n in env.get("nics", [])],
        "default_selection": [n["name"] for n in pick_nics(env)],
        "save_dir": env.get("settings", {}).get("save_dir"),
    }


def tool_probe(args):
    ensure_engine()
    url = args.get("url")
    if not url:
        raise ValueError("url is required")
    return call("/api/probe", "POST", {"url": url}, timeout=90)


def tool_download(args):
    ensure_engine()
    url = args.get("url")
    if not url:
        raise ValueError("url is required")
    env = call("/api/env")
    nics = pick_nics(env, args.get("nics"))
    if not nics:
        raise RuntimeError("no adapter available")

    save_dir = args.get("dir") or env.get("settings", {}).get("save_dir")
    reused = False
    existing = find_active(url, save_dir)
    if existing:
        tid = existing["id"]
        reused = True
    else:
        probe = call("/api/probe", "POST", {"url": url}, timeout=90)
        if not probe.get("ok"):
            raise RuntimeError("probe failed: %s" % probe.get("error"))
        if not probe.get("ranges"):
            raise RuntimeError("server does not support HTTP Range; multi-NIC download impossible")

        body = {
            "urls": [url],
            "nics": [n["id"] for n in nics],
            "save_dir": save_dir,
            "connections": int(args.get("connections") or env.get("settings", {}).get("connections") or 16),
            "chunk_size": int(args.get("chunk_mb") or 8) * 1024 * 1024,
            "verify": "md5" if args.get("md5") else "size",
            "expected_md5": args.get("md5") or "",
            "name": args.get("name") or None,
        }
        r = call("/api/tasks", "POST", body)
        if not r.get("ok"):
            raise RuntimeError("submit failed: %s" % r.get("error"))
        tid = r["ids"][0]

    wait_min = float(args.get("wait_minutes") or 30)
    deadline = time.time() + wait_min * 60 if wait_min else None
    while True:
        tasks = {t["id"]: t for t in call("/api/tasks")["tasks"]}
        t = tasks.get(tid)
        if not t:
            raise RuntimeError("task disappeared")
        if t["status"] in ("done", "error", "canceled"):
            break
        if deadline and time.time() > deadline:
            return {"ok": False, "task_id": tid, "reused": reused, "status": t["status"],
                    "percent": t["percent"], "path": t.get("path"),
                    "note": "still running, call mnd_task later"}
        time.sleep(1.5)

    return {
        "ok": t["status"] == "done",
        "task_id": tid,
        "reused": reused,
        "status": t["status"],
        "path": t.get("path"),
        "size": t.get("size"),
        "md5": t.get("md5"),
        "percent": t.get("percent"),
        "elapsed_sec": t.get("elapsed"),
        "avg_mbps": t.get("speed"),
        "error": t.get("error") or "",
        "nics": [{"name": n["name"], "bytes": n["bytes"]} for n in t.get("nics", [])],
    }


def tool_tasks(_args):
    ensure_engine()
    return {"tasks": call("/api/tasks")["tasks"]}


def tool_task(args):
    ensure_engine()
    tid = args.get("id")
    for t in call("/api/tasks")["tasks"]:
        if t["id"] == tid:
            return t
    raise RuntimeError("task not found: %s" % tid)


def tool_control(args):
    ensure_engine()
    tid = args.get("id")
    action = (args.get("action") or "").lower()
    if action not in ("pause", "resume", "cancel"):
        raise ValueError("action must be pause, resume or cancel")
    return call("/api/tasks/%s/%s" % (tid, action), "POST", {})


def _str(item):
    return {"type": "string", **item}


TOOLS = [
    {
        "name": "mnd_nics",
        "description": "List this machine's adapters, their IPs, link speed and the default "
                       "selection (WLAN 2 + WLAN 3 + WLAN 5) used for multi-NIC downloads.",
        "inputSchema": {"type": "object", "properties": {}},
        "_fn": tool_nics,
    },
    {
        "name": "mnd_probe",
        "description": "Probe an HTTP(S) URL: file name, size, whether the server supports "
                       "HTTP Range (required for multi-NIC downloading).",
        "inputSchema": {
            "type": "object",
            "properties": {"url": _str({"description": "Direct http/https file URL"})},
            "required": ["url"],
        },
        "_fn": tool_probe,
    },
    {
        "name": "mnd_download",
        "description": "Download an HTTP(S) file over several adapters in parallel. Chunks are "
                       "pulled from a shared queue, so the fastest adapter automatically does "
                       "most of the work. Returns path, size, md5 and the bytes each adapter moved.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": _str({"description": "Direct http/https file URL (must support Range)"}),
                "dir": _str({"description": "Save folder, defaults to the engine setting"}),
                "nics": {"type": "array", "items": {"type": "string"},
                         "description": "Adapter names, default WLAN 2 + WLAN 3 + WLAN 5"},
                "connections": {"type": "integer", "description": "Total connections, default 16"},
                "chunk_mb": {"type": "integer", "description": "Chunk size in MB, default 8"},
                "md5": _str({"description": "Expected MD5, enables MD5 verification"}),
                "name": _str({"description": "Override the saved file name"}),
                "wait_minutes": {"type": "number",
                                 "description": "How long to wait before returning the running task id; "
                                                "default 30, 0 waits until done"},
            },
            "required": ["url"],
        },
        "_fn": tool_download,
    },
    {
        "name": "mnd_tasks",
        "description": "List all download tasks (queued, running, paused, done, error).",
        "inputSchema": {"type": "object", "properties": {}},
        "_fn": tool_tasks,
    },
    {
        "name": "mnd_task",
        "description": "Get one download task by id, including per-adapter byte counts.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": _str({"description": "Task id"})},
            "required": ["id"],
        },
        "_fn": tool_task,
    },
    {
        "name": "mnd_control",
        "description": "Pause, resume or cancel a download task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": _str({"description": "Task id"}),
                "action": _str({"description": "pause | resume | cancel"}),
            },
            "required": ["id", "action"],
        },
        "_fn": tool_control,
    },
]


# --------------------------------------------------------------------------
# JSON-RPC plumbing
# --------------------------------------------------------------------------
def reply(msg_id, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(req):
    method = req.get("method")
    msg_id = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        return reply(msg_id, {
            "protocolVersion": PROTOCOL,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "multi-nic-downloader", "version": "1.1.0"},
        })
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return reply(msg_id, {})
    if method == "tools/list":
        return reply(msg_id, {"tools": [{k: v for k, v in t.items() if not k.startswith("_")}
                                        for t in TOOLS]})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        tool = next((t for t in TOOLS if t["name"] == name), None)
        if tool is None:
            return reply(msg_id, error={"code": -32602, "message": "unknown tool: %s" % name})
        try:
            data = tool["_fn"](args)
            text = json.dumps(data, ensure_ascii=False, indent=2)
            return reply(msg_id, {"content": [{"type": "text", "text": text}], "isError": False})
        except Exception as exc:
            return reply(msg_id, {"content": [{"type": "text", "text": "%s: %s" % (type(exc).__name__, exc)}],
                                  "isError": True})
    if method in ("resources/list", "prompts/list"):
        return reply(msg_id, {"resources": []} if method == "resources/list" else {"prompts": []})
    if msg_id is None:
        return None
    return reply(msg_id, error={"code": -32601, "message": "method not found: %s" % method})


def main():
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line.decode("utf-8"))
        except Exception:
            continue
        if isinstance(req, list):
            for one in req:
                handle(one)
        else:
            handle(req)


if __name__ == "__main__":
    main()

