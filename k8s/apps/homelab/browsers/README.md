# browsers — on-demand browsers for you and your AI agents

Open **https://browsers.in.neovara.uk** (tailnet only), give a browser a name,
and a minute later it has:

| What | Tailnet address | In-cluster address |
|---|---|---|
| Desktop you can open and use | `https://b-<name>.in.neovara.uk/` | — |
| MCP endpoint for agents | `https://b-<name>.in.neovara.uk/mcp` | `http://b-<name>.browsers.svc.cluster.local:8931/mcp` |
| File drop for uploads | `https://b-<name>.in.neovara.uk/files/` | `http://b-<name>.browsers.svc.cluster.local:8000/files/` |

No login anywhere: being on the tailnet (or in the cluster) is the access check.

## Connecting an agent

Any MCP client that speaks HTTP (streamable) MCP:

```sh
claude mcp add --transport http browser-research https://b-research.in.neovara.uk/mcp
```

Gemini CLI, Codex, Antigravity and others take the same URL in their MCP config.
claude.ai's own connectors can't reach it: they run in Anthropic's cloud, not on
your tailnet.

Uploading a file through a browser (for example a video to YouTube):

```sh
curl -T clip.mp4 https://b-social.in.neovara.uk/files/clip.mp4   # -> {"path": "/uploads/clip.mp4"}
# then ask the agent to upload /uploads/clip.mp4 with the browser's file upload tool
curl -X DELETE https://b-social.in.neovara.uk/files/clip.mp4
```

## What one instance is

One pod (`b-<name>`) with three containers sharing `/uploads`:

- **browser**: linuxserver Chromium behind its web desktop on :3000. DevTools on
  127.0.0.1:9222 only, so nothing outside the pod can drive it directly.
- **mcp**: Playwright MCP over HTTP on :8931, attached to that Chromium. All
  clients share one browser context, so they see the same signed-in tabs. Two
  agents working at the same time will step on each other: give each job its
  own browser.
- **files**: a 100-line file drop on :8000 (`manager/files.py`). Wiped on restart.

"Keep sign-ins" stores the Chromium profile on a 5Gi Longhorn volume
(`b-<name>-profile`). Delete keeps it, so re-creating a browser with the same
name comes back signed in; "Delete + forget sign-ins" removes it.

## Boundaries

- Everything lives in the `browsers` namespace. The manager's Role reaches only
  this namespace and only Deployments, Services, PVCs, Pods (read) and
  IngressRoutes. No Secrets, nothing cluster-scoped.
- Instances are created at runtime, so they are not in git and Argo CD neither
  shows nor prunes them.
- Each browser container runs with seccomp `Unconfined`, which Chromium's own
  sandbox needs in this image.

`manifests/configmap.yaml` is generated: run `python3 gen-configmap.py` after
editing `manager/`.
