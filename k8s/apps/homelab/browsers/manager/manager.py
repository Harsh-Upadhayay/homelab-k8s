#!/usr/bin/env python3
"""Browser manager: a small web page + JSON API that creates and deletes browser
and desktop instances in the `browsers` namespace.

Two kinds:
  browser  light: Chromium only, agents drive it through Playwright MCP.
  desktop  a full Linux desktop (linuxserver Webtop, Selkies). Agents drive the
           whole screen through Selkies' Pelorus computer-use API, bridged to MCP
           by desktop_mcp.py: window outlines, click/type/key/scroll/drag, app
           launch, screenshots, window management, and optionally a shell.
           The home folder persists, so apps installed into it survive.

A browser instance is one pod with three containers:
  browser  Chromium behind a KasmVNC web desktop (:3000), DevTools on 127.0.0.1:9222
  mcp      Playwright MCP over HTTP (:8931/mcp), attached to that Chromium via CDP
  files    a tiny file drop (:8000/files/) sharing /uploads with the other two, so
           an agent anywhere can push a file and then ask MCP to upload it

and one Service + one tailnet-only IngressRoute:
  https://b-<name>.in.neovara.uk/         the desktop
  https://b-<name>.in.neovara.uk/mcp      MCP endpoint for agents on the tailnet
  https://b-<name>.in.neovara.uk/files/   file drop
In-cluster agents skip Tailscale and use http://b-<name>.browsers.svc.cluster.local.
A desktop instance has the same shape and addresses with a d- prefix:
  desktop (Webtop :3000), mcp (desktop_mcp.py :8931), files (:8000).

The manager talks to the Kubernetes API with its ServiceAccount, whose Role only
reaches this one namespace. Instances are runtime objects created here, not in
git: Argo CD manages the manager, and ignores what the manager creates.

Standard library only, so the whole program is readable in one file.
"""
from __future__ import annotations

import html
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

NS = os.environ.get("NAMESPACE", "browsers")
DOMAIN = os.environ.get("DOMAIN", "in.neovara.uk")
CHROMIUM_IMAGE = os.environ.get("CHROMIUM_IMAGE", "lscr.io/linuxserver/chromium:075b0b99-ls64")
NODE_IMAGE = os.environ.get("NODE_IMAGE", "node:22.23.4-bookworm-slim")
PY_IMAGE = os.environ.get("PY_IMAGE", "alpine:3.24.4")
# Webtop's default flavour: Ubuntu with the Selkies window manager, the one Pelorus
# can read window positions from (on XFCE/KDE flavours it falls back to screenshots).
WEBTOP_IMAGE = os.environ.get("WEBTOP_IMAGE", "lscr.io/linuxserver/webtop:6846b674-ls329")
PLAYWRIGHT_MCP = os.environ.get("PLAYWRIGHT_MCP", "@playwright/mcp@0.0.86")
STORAGE_CLASS = os.environ.get("STORAGE_CLASS", "longhorn-replicated")
TZ = os.environ.get("TZ", "Asia/Tokyo")
PORT = int(os.environ.get("PORT", "8080"))

API = "https://kubernetes.default.svc"
SA = "/var/run/secrets/kubernetes.io/serviceaccount"
LABEL = "browsers.neovara.uk/instance"
MANAGED = {"app.kubernetes.io/managed-by": "browser-manager"}
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,20}[a-z0-9]$")


# ── Kubernetes API (urllib, in-cluster token) ────────────────────────────────────
def k8s(method: str, path: str, body=None, ctype="application/json"):
    with open(f"{SA}/token") as f:
        token = f.read().strip()
    req = urllib.request.Request(API + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Content-Type", ctype)
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=20) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code == 404 and method in ("GET", "DELETE"):
            return None
        raise RuntimeError(f"{method} {path}: {e.code} {e.read()[:300].decode('utf-8', 'replace')}")


P = {
    "pvc": f"/api/v1/namespaces/{NS}/persistentvolumeclaims",
    "deploy": f"/apis/apps/v1/namespaces/{NS}/deployments",
    "svc": f"/api/v1/namespaces/{NS}/services",
    "route": f"/apis/traefik.io/v1alpha1/namespaces/{NS}/ingressroutes",
    "pods": f"/api/v1/namespaces/{NS}/pods",
}


# ── object templates ─────────────────────────────────────────────────────────────
def meta(name: str, inst: str, **extra) -> dict:
    return {"name": name, "namespace": NS, "labels": {LABEL: inst, **MANAGED}, **extra}


def service_and_route(full: str, n: str) -> dict:
    return {
        "svc": {"apiVersion": "v1", "kind": "Service", "metadata": meta(full, n),
                "spec": {"type": "ClusterIP", "selector": {LABEL: n}, "ports": [
                    {"name": "desktop", "port": 80, "targetPort": "desktop"},
                    {"name": "mcp", "port": 8931, "targetPort": "mcp"},
                    {"name": "files", "port": 8000, "targetPort": "files"}]}},
        "route": {"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute", "metadata": meta(full, n),
                  "spec": {"entryPoints": ["websecure"], "tls": {}, "routes": [
                      {"match": f"Host(`{full}.{DOMAIN}`) && PathPrefix(`/mcp`)", "kind": "Rule",
                       "services": [{"name": full, "port": 8931}]},
                      {"match": f"Host(`{full}.{DOMAIN}`) && PathPrefix(`/files`)", "kind": "Rule",
                       "services": [{"name": full, "port": 8000}]},
                      {"match": f"Host(`{full}.{DOMAIN}`)", "kind": "Rule",
                       "services": [{"name": full, "port": 80}]}]}},
    }


def build_desktop(spec: dict) -> dict:
    n, full = spec["name"], f"d-{spec['name']}"
    env = [{"name": "TZ", "value": TZ}, {"name": "PUID", "value": "1000"}, {"name": "PGID", "value": "1000"},
           # Pelorus: the computer-use API desktop_mcp.py bridges to MCP. No
           # PASSWORD is set (tailnet-only, by choice), so it needs no token.
           {"name": "PELORUS", "value": "true"}]
    if spec.get("shell"):
        # Adds Pelorus' shell tool: agents can run commands (and, with the
        # image's passwordless sudo, install system packages).
        env.append({"name": "SELKIES_COMMAND_ENABLED", "value": "true"})
    if spec.get("packages"):
        # linuxserver's universal-package-install mod: installs these distro
        # packages at every start, since system folders reset on restart.
        env += [{"name": "DOCKER_MODS", "value": "linuxserver/mods:universal-package-install"},
                {"name": "INSTALL_PACKAGES", "value": "|".join(spec["packages"].split())}]
    pod = {
        "containers": [
            {"name": "desktop", "image": WEBTOP_IMAGE, "env": env,
             "ports": [{"name": "desktop", "containerPort": 3000}],
             "securityContext": {"seccompProfile": {"type": "Unconfined"}},
             "volumeMounts": [{"name": "home", "mountPath": "/config"},
                              {"name": "shm", "mountPath": "/dev/shm"},
                              {"name": "uploads", "mountPath": "/uploads"}],
             "resources": {"requests": {"cpu": "500m", "memory": "1536Mi"},
                           "limits": {"cpu": spec.get("cpu", "4"), "memory": spec.get("memory", "6Gi")}}},
            {"name": "mcp", "image": PY_IMAGE,
             "command": ["/bin/sh", "-c"],
             "args": ["apk add --no-cache python3 >/dev/null && exec python3 -I /code/desktop_mcp.py"],
             "ports": [{"name": "mcp", "containerPort": 8931}],
             "volumeMounts": [{"name": "code", "mountPath": "/code"}],
             "resources": {"requests": {"cpu": "10m", "memory": "32Mi"},
                           "limits": {"cpu": "500m", "memory": "256Mi"}}},
            {"name": "files", "image": PY_IMAGE,
             "command": ["/bin/sh", "-c"],
             "args": ["apk add --no-cache python3 >/dev/null && exec python3 -I /code/files.py"],
             "ports": [{"name": "files", "containerPort": 8000}],
             "volumeMounts": [{"name": "uploads", "mountPath": "/uploads"},
                              {"name": "code", "mountPath": "/code"}],
             "resources": {"requests": {"cpu": "10m", "memory": "32Mi"},
                           "limits": {"cpu": "500m", "memory": "128Mi"}}},
        ],
        "volumes": [
            ({"name": "home", "persistentVolumeClaim": {"claimName": f"{full}-home"}}
             if spec.get("persistent") else {"name": "home", "emptyDir": {}}),
            {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "2Gi"}},
            {"name": "uploads", "emptyDir": {"sizeLimit": f"{spec.get('uploads_gi', 20)}Gi"}},
            {"name": "code", "configMap": {"name": "browser-manager-code"}},
        ],
    }
    if spec.get("node"):
        pod["nodeSelector"] = {"kubernetes.io/hostname": spec["node"]}
    sel = {LABEL: n}
    objs = {"deploy": {"apiVersion": "apps/v1", "kind": "Deployment",
                       "metadata": meta(full, n, annotations={"browsers.neovara.uk/spec": json.dumps(spec)}),
                       "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                                "selector": {"matchLabels": sel},
                                "template": {"metadata": {"labels": {**sel, **MANAGED}}, "spec": pod}}},
            **service_and_route(full, n)}
    if spec.get("persistent"):
        objs["pvc"] = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta(f"{full}-home", n),
                       "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": STORAGE_CLASS,
                                "resources": {"requests": {"storage": f"{spec.get('home_gi', 20)}Gi"}}}}
    return objs


def build(spec: dict) -> dict:
    return build_desktop(spec) if spec.get("kind") == "desktop" else build_browser(spec)


def build_browser(spec: dict) -> dict:
    n = spec["name"]
    full = f"b-{n}"
    flags = " ".join(["--remote-debugging-port=9222", "--user-data-dir=/config/profile",
                      "--no-first-run", "--start-maximized", spec.get("chrome_flags", "").strip()]).strip()
    if spec.get("start_url"):
        flags += " " + spec["start_url"]
    mcp_args = ["--cdp-endpoint", "http://127.0.0.1:9222", "--port", "8931", "--host", "0.0.0.0",
                # Reached through Traefik and cluster DNS, so the Host header is never
                # localhost; the tailnet is the access boundary (no login, by choice).
                "--allowed-hosts", "*",
                # One shared context = every client sees the same signed-in tabs.
                "--shared-browser-context",
                # Remote clients send their own (non-existent here) workspace roots;
                # without this, uploads from /uploads would be refused.
                "--allow-unrestricted-file-access",
                "--output-dir", "/uploads/out", "--file-paths", "absolute"]
    pod = {
        "nodeSelector": spec.get("node") and {"kubernetes.io/hostname": spec["node"]} or None,
        "containers": [
            {"name": "browser", "image": CHROMIUM_IMAGE,
             "env": [{"name": "TZ", "value": TZ}, {"name": "PUID", "value": "1000"},
                     {"name": "PGID", "value": "1000"}, {"name": "CHROME_CLI", "value": flags}],
             "ports": [{"name": "desktop", "containerPort": 3000}],
             # Chromium's sandbox needs syscalls the default seccomp profile blocks
             # (linuxserver's documented requirement for this image).
             "securityContext": {"seccompProfile": {"type": "Unconfined"}},
             "volumeMounts": [{"name": "profile", "mountPath": "/config"},
                              {"name": "shm", "mountPath": "/dev/shm"},
                              {"name": "uploads", "mountPath": "/uploads"}],
             "resources": {"requests": {"cpu": "250m", "memory": "1Gi"},
                           "limits": {"cpu": spec.get("cpu", "2"), "memory": spec.get("memory", "3Gi")}}},
            {"name": "mcp", "image": NODE_IMAGE,
             "command": ["/bin/sh", "-c"],
             "args": [f"npm install -g --silent {PLAYWRIGHT_MCP} && cd /uploads && exec playwright-mcp "
                      + " ".join(f"'{a}'" for a in mcp_args)],
             "ports": [{"name": "mcp", "containerPort": 8931}],
             "volumeMounts": [{"name": "uploads", "mountPath": "/uploads"}],
             "resources": {"requests": {"cpu": "50m", "memory": "128Mi"},
                           "limits": {"cpu": "1", "memory": "768Mi"}}},
            {"name": "files", "image": PY_IMAGE,
             "command": ["/bin/sh", "-c"],
             "args": ["apk add --no-cache python3 >/dev/null && exec python3 -I /code/files.py"],
             "ports": [{"name": "files", "containerPort": 8000}],
             "volumeMounts": [{"name": "uploads", "mountPath": "/uploads"},
                              {"name": "code", "mountPath": "/code"}],
             "resources": {"requests": {"cpu": "10m", "memory": "32Mi"},
                           "limits": {"cpu": "500m", "memory": "128Mi"}}},
        ],
        "volumes": [
            ({"name": "profile", "persistentVolumeClaim": {"claimName": f"{full}-profile"}}
             if spec.get("persistent") else {"name": "profile", "emptyDir": {}}),
            {"name": "shm", "emptyDir": {"medium": "Memory", "sizeLimit": "1Gi"}},
            {"name": "uploads", "emptyDir": {"sizeLimit": f"{spec.get('uploads_gi', 20)}Gi"}},
            {"name": "code", "configMap": {"name": "browser-manager-code"}},
        ],
    }
    if not pod["nodeSelector"]:
        del pod["nodeSelector"]
    sel = {LABEL: n}
    objs = {
        "deploy": {"apiVersion": "apps/v1", "kind": "Deployment",
                   "metadata": meta(full, n, annotations={"browsers.neovara.uk/spec": json.dumps(spec)}),
                   "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                            "selector": {"matchLabels": sel},
                            "template": {"metadata": {"labels": {**sel, **MANAGED}}, "spec": pod}}},
        "svc": {"apiVersion": "v1", "kind": "Service", "metadata": meta(full, n),
                "spec": {"type": "ClusterIP", "selector": sel, "ports": [
                    {"name": "desktop", "port": 80, "targetPort": "desktop"},
                    {"name": "mcp", "port": 8931, "targetPort": "mcp"},
                    {"name": "files", "port": 8000, "targetPort": "files"}]}},
        # Same shape as every internal route in this repo: websecure, *.in name,
        # default TLSStore wildcard cert, reachable only via traefik-internal.
        "route": {"apiVersion": "traefik.io/v1alpha1", "kind": "IngressRoute", "metadata": meta(full, n),
                  "spec": {"entryPoints": ["websecure"], "tls": {}, "routes": [
                      {"match": f"Host(`{full}.{DOMAIN}`) && PathPrefix(`/mcp`)", "kind": "Rule",
                       "services": [{"name": full, "port": 8931}]},
                      {"match": f"Host(`{full}.{DOMAIN}`) && PathPrefix(`/files`)", "kind": "Rule",
                       "services": [{"name": full, "port": 8000}]},
                      {"match": f"Host(`{full}.{DOMAIN}`)", "kind": "Rule",
                       "services": [{"name": full, "port": 80}]}]}},
    }
    if spec.get("persistent"):
        objs["pvc"] = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": meta(f"{full}-profile", n),
                       "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": STORAGE_CLASS,
                                "resources": {"requests": {"storage": f"{spec.get('profile_gi', 5)}Gi"}}}}
    return objs


# ── operations ───────────────────────────────────────────────────────────────────
def clean_spec(raw: dict) -> dict:
    name = str(raw.get("name", "")).strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("name: 3–22 characters, lowercase letters, digits and dashes")
    url = str(raw.get("start_url") or "").strip()
    if url and not re.match(r"^https?://\S+$", url):
        raise ValueError("start URL must start with http:// or https://")
    flags = str(raw.get("chrome_flags") or "").strip()
    if flags and not re.match(r"^(--[a-z0-9-]+(=[^\s'\"]+)?\s*)+$", flags):
        raise ValueError("Chrome flags must be --flag or --flag=value, space separated")
    node = str(raw.get("node") or "").strip()
    if node and not re.match(r"^[a-z0-9-]+$", node):
        raise ValueError("node name is invalid")
    mem = str(raw.get("memory") or ("6Gi" if raw.get("kind") == "desktop" else "3Gi"))
    if not re.match(r"^\d+(Mi|Gi)$", mem):
        raise ValueError("memory must look like 3Gi")
    kind = "desktop" if raw.get("kind") == "desktop" else "browser"
    pkgs = " ".join(str(raw.get("packages") or "").replace(",", " ").split())
    if pkgs and not re.match(r"^[a-z0-9][a-z0-9.+-]*( [a-z0-9][a-z0-9.+-]*)*$", pkgs):
        raise ValueError("packages: distro package names separated by spaces")
    return {"name": name, "kind": kind, "shell": kind == "desktop" and bool(raw.get("shell", True)),
            "packages": pkgs if kind == "desktop" else "",
            "home_gi": int(raw.get("home_gi") or 20),
            "persistent": bool(raw.get("persistent", True)),
            "start_url": url, "chrome_flags": flags, "node": node, "memory": mem,
            "profile_gi": int(raw.get("profile_gi") or 5), "uploads_gi": int(raw.get("uploads_gi") or 20),
            "created": time.strftime("%Y-%m-%d %H:%M")}


def create(raw: dict) -> dict:
    spec = clean_spec(raw)
    for pre in ("b-", "d-"):  # one name, one instance, whatever its kind
        if k8s("GET", f"{P['deploy']}/{pre}{spec['name']}"):
            raise ValueError(f"something named {spec['name']} already exists")
    objs = build(spec)
    for kind in ("pvc", "svc", "route", "deploy"):  # PVC first so the pod can bind
        if kind in objs:
            if kind == "pvc" and k8s("GET", f"{P['pvc']}/{objs['pvc']['metadata']['name']}"):
                continue  # re-use a profile kept from an earlier browser of the same name
            k8s("POST", P[kind], objs[kind])
    return spec


def full_name(name: str) -> str:
    for pre in ("d-", "b-"):
        if k8s("GET", f"{P['deploy']}/{pre}{name}"):
            return pre + name
    raise ValueError(f"no browser or desktop named {name}")


def delete(name: str, drop_profile: bool) -> None:
    full = full_name(name)
    for kind in ("deploy", "svc", "route"):
        k8s("DELETE", f"{P[kind]}/{full}")
    if drop_profile:  # browsers keep a -profile volume, desktops a -home volume
        k8s("DELETE", f"{P['pvc']}/{full}-{'home' if full.startswith('d-') else 'profile'}")


def restart(name: str) -> None:
    patch = {"spec": {"template": {"metadata": {"annotations": {
        "browsers.neovara.uk/restartedAt": time.strftime("%Y-%m-%dT%H:%M:%S")}}}}}
    k8s("PATCH", f"{P['deploy']}/{full_name(name)}", patch, "application/strategic-merge-patch+json")


def listing() -> list[dict]:
    sel = urllib.parse.quote("app.kubernetes.io/managed-by=browser-manager")
    deps = (k8s("GET", f"{P['deploy']}?labelSelector={sel}") or {}).get("items", [])
    pods = (k8s("GET", f"{P['pods']}?labelSelector={sel}") or {}).get("items", [])
    out = []
    for d in deps:
        n = d["metadata"]["labels"][LABEL]
        spec = json.loads(d["metadata"].get("annotations", {}).get("browsers.neovara.uk/spec", "{}"))
        mine = [p for p in pods if p["metadata"]["labels"].get(LABEL) == n]
        state = "starting"
        for p in mine:
            cs = p.get("status", {}).get("containerStatuses", [])
            if cs and all(c.get("ready") for c in cs):
                state = "ready"
            elif any((c.get("state", {}).get("waiting") or {}).get("reason") == "CrashLoopBackOff" for c in cs):
                state = "failing"
        full = d["metadata"]["name"]
        out.append({"name": n, "kind": spec.get("kind", "browser"), "state": state, "spec": spec,
                    "desktop": f"https://{full}.{DOMAIN}/",
                    "mcp": f"https://{full}.{DOMAIN}/mcp",
                    "files": f"https://{full}.{DOMAIN}/files/",
                    "mcp_cluster": f"http://{full}.{NS}.svc.cluster.local:8931/mcp",
                    "files_cluster": f"http://{full}.{NS}.svc.cluster.local:8000/files/"})
    return sorted(out, key=lambda x: x["name"])


# ── web page ─────────────────────────────────────────────────────────────────────
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Browsers</title>
<style>
:root{color-scheme:light dark;--bg:light-dark(#f6f7f9,#111418);--card:light-dark(#fff,#1a1f26);--line:light-dark(#dde1e6,#2a313b);--ink:light-dark(#14181d,#e8ecf1);--mute:light-dark(#5c6670,#9aa4af);--acc:#1f6feb}
*{box-sizing:border-box;min-width:0}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,sans-serif;padding:20px max(4vw,16px)}
h1{font-size:26px;margin:0 0 4px}.sub{color:var(--mute);margin:0 0 18px}
.grid{display:grid;grid-template-columns:minmax(0,2fr) minmax(0,1fr);gap:18px}@media(max-width:860px){.grid{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:12px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between}
.name{font-weight:700;font-size:17px}.st{font-size:13px;padding:2px 8px;border-radius:99px;background:var(--line)}
.st.ready{background:#1a7f37;color:#fff}.st.failing{background:#cf222e;color:#fff}
.links{display:grid;grid-template-columns:7em minmax(0,1fr) auto;gap:4px 8px;margin-top:10px;font-size:14px;align-items:center}
.links span{color:var(--mute)}code{overflow-wrap:anywhere;font-size:13px}
button,input,select{font:inherit;font-size:16px}button{min-height:40px;padding:0 12px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
button.p{background:var(--acc);border-color:var(--acc);color:#fff}button.d{color:#cf222e}
label{display:block;font-size:14px;margin:10px 0 4px}input,select{width:100%;padding:8px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink)}
.chk{display:flex;gap:8px;align-items:center}.chk input{width:auto}
#msg{min-height:1.5em;color:var(--mute);font-size:14px}.empty{color:var(--mute)}
</style></head><body>
<h1>Browsers and desktops</h1><p class="sub">Each one has a screen you can open, an MCP address for agents, and a file drop. Tailnet only.</p>
<div class="grid"><div id="list"><p class="empty">Loading…</p></div>
<form class="card" id="f"><div class="name">New</div>
<label for="kind">Type</label><select id="kind"><option value="browser">Browser: Chromium only, light (about 1 GB)</option><option value="desktop">Desktop: full Linux desktop, agents control the screen (about 2 GB)</option></select>
<label for="n">Name</label><input id="n" required pattern="[a-z][a-z0-9-]{1,20}[a-z0-9]" placeholder="research">
<label class="chk"><input type="checkbox" id="persist" checked> Keep sign-ins and files (saved to disk)</label>
<div id="deskopts" hidden><label class="chk"><input type="checkbox" id="shell" checked> Let agents run shell commands</label>
<label for="pkgs">Packages to install at every start (optional)</label><input id="pkgs" placeholder="vlc ffmpeg"></div>
<div id="browseropts"><label for="url">Open at start (optional)</label><input id="url" placeholder="https://gemini.google.com"></div>
<label for="mem">Memory limit</label><select id="mem"><option>3Gi</option><option>2Gi</option><option>6Gi</option><option>8Gi</option></select>
<div id="flagopts"><label for="flags">Extra Chrome flags (optional)</label><input id="flags" placeholder="--lang=en-US"></div>
<label for="node">Pin to node (optional)</label><input id="node" placeholder="k3s-worker-3">
<p></p><button class="p" type="submit">Create browser</button><div id="msg" aria-live="polite"></div></form></div>
<script>
{
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const $=id=>document.getElementById(id),msg=t=>$("msg").textContent=t;
async function api(m,p,b){const r=await fetch(p,{method:m,headers:{"Content-Type":"application/json"},body:b?JSON.stringify(b):undefined});const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||r.status);return j}
function link(label,url,open){return `<span>${label}</span><code>${esc(url)}</code><button type="button" data-copy="${esc(url)}">Copy</button>`}
async function load(){try{const l=await api("GET","/api/browsers");
$("list").innerHTML=l.length?l.map(b=>`<div class="card"><div class="row"><div><span class="name">${esc(b.name)}</span> <span class="st">${esc(b.kind)}</span> <span class="st ${esc(b.state)}">${esc(b.state)}</span></div>
<div><a href="${esc(b.desktop)}" target="_blank" rel="noopener"><button type="button" class="p">Open ${b.kind==="desktop"?"desktop":"browser"}</button></a> <button type="button" data-restart="${esc(b.name)}">Restart</button> <button type="button" class="d" data-del="${esc(b.name)}">Delete</button>${b.spec.persistent?` <button type="button" class="d" data-del="${esc(b.name)}" data-drop="1">Delete + forget ${b.kind==="desktop"?"files":"sign-ins"}</button>`:""}</div></div>
<div class="links">${link("MCP (tailnet)",b.mcp)}${link("MCP (cluster)",b.mcp_cluster)}${link("Files",b.files)}${link("Files (cluster)",b.files_cluster)}</div>
<div class="sub" style="margin:8px 0 0">${b.spec.persistent?"Kept on disk":"Fresh each restart"}${b.kind==="desktop"?(b.spec.shell?" · agents can use the shell":" · no agent shell"):""} · created ${esc(b.spec.created)}</div></div>`).join(""):`<p class="empty">No browsers yet. Create one on the right.</p>`}catch(e){$("list").innerHTML=`<p class="empty">Could not list browsers: ${esc(e.message)}</p>`}}
document.addEventListener("click",async e=>{const t=e.target;
if(t.dataset.copy){navigator.clipboard.writeText(t.dataset.copy).then(()=>{t.textContent="Copied"},()=>{t.textContent="Select it"});}
if(t.dataset.restart){await api("POST",`/api/browsers/${t.dataset.restart}/restart`).catch(x=>msg(x.message));load()}
if(t.dataset.del){const n=t.dataset.del;if(t.dataset.confirm!=="1"){t.dataset.confirm="1";t.textContent="Click again to delete";return}
const drop=t.dataset.drop==="1";await api("DELETE",`/api/browsers/${n}?profile=${drop?1:0}`).catch(x=>msg(x.message));load()}});
$("f").addEventListener("submit",async e=>{e.preventDefault();msg("Creating…");
try{await api("POST","/api/browsers",{kind:$("kind").value,shell:$("shell").checked,packages:$("pkgs").value,name:$("n").value,persistent:$("persist").checked,start_url:$("url").value,memory:$("mem").value,chrome_flags:$("flags").value,node:$("node").value});msg("Created. It takes a minute or two to start (a desktop's first start downloads about 2–3 GB).");$("f").reset();kindSync();load()}catch(x){msg(x.message)}});
const kindSync=()=>{const d=$("kind").value==="desktop";$("deskopts").hidden=!d;$("browseropts").hidden=d;$("flagopts").hidden=d;$("mem").value=d?"6Gi":"3Gi"};
$("kind").addEventListener("change",kindSync);kindSync();
load();setInterval(load,10000);
}
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *a):
        print(f"[manager] {self.address_string()} {fmt % a}", flush=True)

    def send(self, code: int, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def guard(self, fn):
        try:
            fn()
        except ValueError as e:
            self.send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 — surface API errors to the page
            self.send(500, {"error": str(e)})

    def do_GET(self):  # noqa: N802
        if self.path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if self.path.startswith("/api/browsers"):
            return self.guard(lambda: self.send(200, listing()))
        self.send(200, PAGE, "text/html; charset=utf-8")

    def do_POST(self):  # noqa: N802
        m = re.match(r"^/api/browsers/([a-z0-9-]+)/restart$", self.path)
        if m:
            return self.guard(lambda: (restart(m.group(1)), self.send(200, {"ok": True})))
        if self.path == "/api/browsers":
            n = int(self.headers.get("Content-Length") or 0)
            raw = json.loads(self.rfile.read(n) or b"{}")
            return self.guard(lambda: self.send(201, create(raw)))
        self.send(404, {"error": "not found"})

    def do_DELETE(self):  # noqa: N802
        m = re.match(r"^/api/browsers/([a-z0-9-]+)(\?profile=([01]))?$", self.path)
        if not m:
            return self.send(404, {"error": "not found"})
        self.guard(lambda: (delete(m.group(1), m.group(3) == "1"), self.send(200, {"ok": True})))


if __name__ == "__main__":
    print(f"[manager] serving on :{PORT}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
