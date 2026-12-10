#!/usr/bin/env python3
"""MCP bridge for a desktop instance (the `mcp` container of a desktop pod).

Selkies' Pelorus already gives the desktop an agent-control API over HTTP:
accessibility outlines of every window, click/type/key/scroll/drag, launching
apps, screenshots, window management, and (when enabled) a shell. It does not
speak MCP. This ~200-line server is the adapter, so any MCP client can use it:

  Claude Code:  claude mcp add --transport http desk https://d-<name>.in.neovara.uk/mcp

Tools exposed:
  * every tool Pelorus lists at GET /api/pelorus/tools, forwarded to POST /tool
  * desktop_overview      GET  /desktop              outputs and windows
  * window_outline        GET  /window/{id}/outline  a window's controls as text
  * window_action         POST /window/{id}/{verb}   activate, close, maximize, ...

Pelorus is reached on the pod's loopback (https://127.0.0.1:3001, self-signed),
so no traffic leaves the pod. Transport is MCP "streamable HTTP" in its simplest
form: JSON-RPC over POST, plain JSON replies, no server-initiated stream.

NOTE: Pelorus documents /tools and /tool but not their field names. This bridge
accepts the common shapes (name + input_schema / inputSchema / parameters) and
sends {"name", "arguments", "input"}. If a live test shows different names,
adjust pelorus_tools() and call_pelorus_tool() only.
"""
from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.environ.get("PELORUS_URL", "https://127.0.0.1:3001/api/pelorus")
PORT = int(os.environ.get("PORT", "8931"))
CTX = ssl._create_unverified_context()  # loopback to Selkies' self-signed cert only

STATIC = [
    {"name": "desktop_overview",
     "description": "List the desktop's outputs and every open window with its id, title and state. Start here.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "window_outline",
     "description": "Describe one window's controls as numbered, model-readable text (from the accessibility tree).",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "string", "description": "window id from desktop_overview"}},
                     "required": ["id"]}},
    {"name": "window_action",
     "description": "Activate, close, minimize, restore, maximize or unmaximize a window.",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": "string"},
         "verb": {"type": "string", "enum": ["activate", "close", "minimize", "restore", "maximize", "unmaximize"]}},
         "required": ["id", "verb"]}},
]


def pelorus(method: str, path: str, body=None):
    req = urllib.request.Request(BASE + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=120) as r:
            raw = r.read()
            ctype = r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Pelorus {method} {path}: {e.code} {e.read()[:300].decode('utf-8', 'replace')}")
    if ctype.startswith("image/"):
        import base64
        return {"__image__": base64.b64encode(raw).decode(), "mime": ctype.split(";")[0]}
    try:
        return json.loads(raw or b"null")
    except json.JSONDecodeError:
        return raw.decode("utf-8", "replace")


def pelorus_tools() -> list[dict]:
    data = pelorus("GET", "/tools")
    items = data.get("tools", data) if isinstance(data, dict) else data
    if isinstance(items, dict):  # {"click": {...}, ...}
        items = [dict(v, name=k) for k, v in items.items()]
    out = []
    for t in items or []:
        if not isinstance(t, dict) or "name" not in t:
            continue
        schema = t.get("inputSchema") or t.get("input_schema") or t.get("parameters") or {"type": "object"}
        out.append({"name": t["name"], "description": t.get("description", ""), "inputSchema": schema})
    return out


def call_pelorus_tool(name: str, args: dict):
    return pelorus("POST", "/tool", {"name": name, "arguments": args, "input": args})


def to_content(result) -> list[dict]:
    """Pelorus results -> MCP content: images as image parts, the rest as text."""
    parts = []

    def walk(v):
        if isinstance(v, dict):
            if "__image__" in v:
                parts.append({"type": "image", "data": v["__image__"], "mimeType": v.get("mime", "image/png")})
                return True
            for k in ("image", "screenshot", "png", "data"):
                s = v.get(k)
                if isinstance(s, str) and len(s) > 200 and s[:4] in ("iVBO", "/9j/", "UklG"):
                    mime = {"iVBO": "image/png", "/9j/": "image/jpeg", "UklG": "image/webp"}[s[:4]]
                    parts.append({"type": "image", "data": s, "mimeType": v.get("mime", mime)})
                    rest = {kk: vv for kk, vv in v.items() if kk != k}
                    if rest:
                        parts.append({"type": "text", "text": json.dumps(rest)})
                    return True
        return False

    if not walk(result):
        parts.append({"type": "text", "text": result if isinstance(result, str) else json.dumps(result, indent=1)})
    return parts


def handle(msg: dict):
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:  # notification (e.g. notifications/initialized): no reply
        return None
    try:
        if method == "initialize":
            res = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                   "capabilities": {"tools": {}},
                   "serverInfo": {"name": "desktop", "version": "0.1.0"},
                   "instructions": "Control a Linux desktop. Call desktop_overview first, then window_outline "
                                   "to see a window's controls, then act with the desktop tools."}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            try:
                dyn = pelorus_tools()
            except Exception as e:  # noqa: BLE001 — still offer the static tools
                print(f"[desktop-mcp] tools list failed: {e}", flush=True)
                dyn = []
            res = {"tools": STATIC + [t for t in dyn if t["name"] not in {s["name"] for s in STATIC}]}
        elif method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            if name == "desktop_overview":
                out = pelorus("GET", "/desktop")
            elif name == "window_outline":
                out = pelorus("GET", f"/window/{args['id']}/outline")
            elif name == "window_action":
                out = pelorus("POST", f"/window/{args['id']}/{args['verb']}", {})
            else:
                out = call_pelorus_tool(name, args)
            res = {"content": to_content(out)}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}
    except Exception as e:  # noqa: BLE001 — tool errors go back to the model
        if method == "tools/call":
            return {"jsonrpc": "2.0", "id": mid, "result": {"isError": True,
                                                            "content": [{"type": "text", "text": str(e)}]}}
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        print(f"[desktop-mcp] {fmt % a}", flush=True)

    def _send(self, code, obj=None):
        data = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            return self._send(200, {"ok": True})
        self._send(405, {"error": "this server answers MCP over POST only"})

    def do_DELETE(self):  # noqa: N802 — session end; we keep no sessions
        self._send(200, {})

    def do_POST(self):  # noqa: N802
        if not self.path.startswith("/mcp"):
            return self._send(404, {"error": "not found"})
        try:
            msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        if isinstance(msg, list):
            replies = [r for r in (handle(m) for m in msg) if r is not None]
            return self._send(200, replies) if replies else self._send(202)
        reply = handle(msg)
        return self._send(200, reply) if reply is not None else self._send(202)


if __name__ == "__main__":
    print(f"[desktop-mcp] serving MCP on :{PORT}/mcp -> {BASE}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
