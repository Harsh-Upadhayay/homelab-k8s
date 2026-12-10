#!/usr/bin/env python3
"""File drop for one browser instance (the `files` container).

Playwright MCP can only upload files that are on ITS disk, but agents live
elsewhere (your Mac, another pod). So an agent first pushes the file here, gets
back its path, and passes that path to the MCP upload tool:

  curl -T clip.mp4 https://b-<name>.in.neovara.uk/files/clip.mp4
      -> {"path": "/uploads/clip.mp4", "bytes": 12345678}
  (MCP) browser_file_upload paths=["/uploads/clip.mp4"]
  curl -X DELETE https://b-<name>.in.neovara.uk/files/clip.mp4

GET /files/ lists files; GET /files/<name> downloads (e.g. screenshots the MCP
saved under /uploads/out). Storage is the pod's emptyDir: it is wiped when the
browser restarts, which is the point of a drop, not a store.
"""
import json
import os
import re
import shutil
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = "/uploads"
SAFE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


def target(path: str):
    rel = path[len("/files/"):] if path.startswith("/files/") else None
    if rel is None:
        return None
    parts = [p for p in rel.split("/") if p]
    if not parts or len(parts) > 2 or not all(SAFE.match(p) and p not in (".", "..") for p in parts):
        return None
    return os.path.join(ROOT, *parts)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        print(f"[files] {fmt % a}", flush=True)

    def reply(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path in ("/files", "/files/"):
            items = []
            for dirpath, _, names in os.walk(ROOT):
                for n in names:
                    p = os.path.join(dirpath, n)
                    items.append({"path": p, "bytes": os.path.getsize(p)})
            return self.reply(200, items)
        if self.path == "/healthz":
            return self.reply(200, {"ok": True})
        p = target(self.path)
        if not p or not os.path.isfile(p):
            return self.reply(404, {"error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(os.path.getsize(p)))
        self.end_headers()
        with open(p, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1 << 20)

    def do_PUT(self):  # noqa: N802
        p = target(self.path)
        length = self.headers.get("Content-Length")
        if not p or length is None:
            return self.reply(400, {"error": "PUT /files/<name> with a Content-Length"})
        os.makedirs(os.path.dirname(p), exist_ok=True)
        left, tmp = int(length), p + ".part"
        with open(tmp, "wb") as f:
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            os.unlink(tmp)
            return self.reply(400, {"error": "upload ended early"})
        os.replace(tmp, p)
        self.reply(201, {"path": p, "bytes": os.path.getsize(p)})

    def do_DELETE(self):  # noqa: N802
        p = target(self.path)
        if not p or not os.path.isfile(p):
            return self.reply(404, {"error": "not found"})
        os.unlink(p)
        self.reply(200, {"deleted": p})


if __name__ == "__main__":
    os.makedirs(ROOT, exist_ok=True)
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
