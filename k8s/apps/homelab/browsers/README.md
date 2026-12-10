# browsers — on-demand browsers and desktops for you and your AI agents

Open **https://browsers.in.neovara.uk** (tailnet only), pick a type, give it a
name, and a minute later it is running. There are two types:

- **Browser** (`b-<name>`): just Chromium. Agents drive web pages through
  Playwright MCP. Light (about 1–2 GB RAM). Use it for web jobs like posting.
- **Desktop** (`d-<name>`): a full Ubuntu desktop (linuxserver Webtop). Agents
  get screen control (screenshot, click, type, keys, windows) and, if you tick
  it, a shell. You or an agent can install any Linux app (Antigravity, VS Code,
  ...). Heavier (about 2–6 GB RAM). Use it when a job needs more than a browser.

A browser instance has:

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

## Desktop instances

| What | Tailnet address | In-cluster address |
|---|---|---|
| Desktop you can open and use | `https://d-<name>.in.neovara.uk/` | — |
| MCP endpoint (screen control) | `https://d-<name>.in.neovara.uk/mcp` | `http://d-<name>.browsers.svc.cluster.local:8931/mcp` |
| File drop | `https://d-<name>.in.neovara.uk/files/` | `http://d-<name>.browsers.svc.cluster.local:8000/files/` |

```sh
claude mcp add --transport http desk https://d-dev.in.neovara.uk/mcp
```

How it works: Webtop ships **Pelorus**, a computer-use API for its desktop
(screenshots, mouse, keyboard, window list and outlines). `manager/desktop_mcp.py`
is a small MCP server in the pod that turns Pelorus into MCP tools: it lists
whatever tools Pelorus offers and adds `desktop_overview`, `window_outline`
and `window_action`. Pelorus's own built-in agent (`/run`) needs an API key and
is not used. With **Shell** ticked (`SELKIES_COMMAND_ENABLED`), Pelorus also
offers a command tool, and the user has passwordless sudo, so an agent can
`apt install` anything.

Installed apps last only if they live somewhere that survives a restart:

- **Packages** field: distro packages installed at every start through the
  linuxserver `universal-package-install` mod. Simple, but slows start-up.
- **Home folder** (`d-<name>-home`, 20Gi Longhorn): AppImages, tarballs,
  `~/.local` installs and app settings stay. "Delete" keeps it, "Delete +
  forget" removes it.
- Anything `apt install`ed by hand outside the home folder is gone on restart.

Not yet checked on the real cluster: the exact field names of Pelorus's
`/tool` call (the bridge sends `name`, `arguments` and `input` to cover the
likely ones), that the pinned Webtop tag includes Pelorus, and the
`INSTALL_PACKAGES` separator (`|`). If screen tools fail, check the `mcp`
container's log first.

## What one browser instance is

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
- Each browser and desktop container runs with seccomp `Unconfined`, which
  Chromium's own sandbox needs in these images.
- A desktop with Shell gives any agent on the tailnet root inside that pod
  (not on the node). Its Pelorus API has no login, like everything here.

`manifests/configmap.yaml` is generated: run `python3 gen-configmap.py` after
editing `manager/`.
