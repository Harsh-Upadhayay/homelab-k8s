# gta-clips — PS5 GTA 6 recordings to YouTube, TikTok and Instagram, hands-off

You press **Broadcast** on the PS5 when you start playing. Everything after that
runs on the cluster: the session is recorded, Gemini (through its website, on
your Gemini Pro plan) picks the moments, ffmpeg cuts the videos, and Claude
(Claude Code on your Claude Pro plan) posts them through a real browser. No
platform APIs, no third-party posting tools.

```
PS5 ──Broadcast (RTMP)──▶ gta-capture ──▶ /recordings/incoming
  ▲ DNS: Twitch ingest = worker-3            │
  └────────── dnsmasq ◀──────────────────────┘
                                             ▼
          gta-cutter (CronJob, every 10 min): raw MP4 → 720p proxies
                                             ▼
   gta-browser-agent, 01:00 + 04:00: Chromium + Claude → gemini.google.com → moments JSON
                                             ▼
          gta-cutter: shorts (9:16) · story episodes · free-roam compilations · weekly best-of
                                             ▼
   gta-browser-agent, 18:00: Claude → YouTube Studio, TikTok, Instagram (web)
```

## Moving parts

| Piece | File | What it does |
|---|---|---|
| Fake Twitch | `manifests/capture.yaml` | dnsmasq answers Twitch ingest names with worker-3's IP; nginx-rtmp records each broadcast. hostPorts 53 and 1935 on `k3s-worker-3` only. |
| Cutter | `manifests/cutter-cronjob.yaml`, `processor/process.py` | Remux, 55-min 720p proxies for Gemini, then cuts from the moment lists. |
| Browser + agent | `manifests/browser-agent.yaml`, `agent/*` | Chromium with a web desktop at `https://gta-browser.in.neovara.uk` (tailnet only) and a Claude Code sidecar driving it through Playwright MCP. |
| Code | `manifests/configmap.yaml` | **Generated.** Run `python3 gen-configmap.py` after editing `processor/` or `agent/`. |

## One-time setup

1. **Check disk.** `gta-recordings` asks for 300Gi on worker-3's HDD Longhorn, shared with Immich.
2. **Store two secrets in SSM**, then force ESO to sync:
   ```sh
   # On your Mac: prints a long-lived token for your Claude Pro subscription.
   claude setup-token
   aws ssm put-parameter --type SecureString \
     --name /neovara/homeinfra/gta-clips/claude-oauth-token --value '<token>'
   aws ssm put-parameter --type SecureString \
     --name /neovara/homeinfra/gta-clips/browser-password --value '<pick one>'
   kubectl annotate externalsecret -n gta-clips gta-agent-claude force-sync=$(date +%s) --overwrite
   kubectl annotate externalsecret -n gta-clips gta-browser-auth force-sync=$(date +%s) --overwrite
   ```
3. **Sign in once** at `https://gta-browser.in.neovara.uk` (user `harsh`) to
   gemini.google.com, studio.youtube.com, tiktok.com and instagram.com.
4. **PS5:** sign in to Twitch (Settings > Users and Accounts > Linked Services),
   then Settings > Network > Set Up Internet Connection > your Wi-Fi > Advanced
   Settings > DNS Manual: primary **192.168.1.24**, secondary **192.168.1.24**.
   Use the same address twice on purpose: a public secondary would occasionally
   send a broadcast to the real Twitch, live.
5. **Test:** start a 2-minute Broadcast, stop it, and check
   `kubectl logs -n gta-clips deploy/gta-capture -c rtmp` shows a publish and
   `/recordings/incoming` gets an `.flv`. If the PS5 says it can't connect, the
   plain-RTMP Twitch endpoint this relies on is gone (see below).

## Daily use

Press Broadcast (Twitch) when you start playing, stop it when you're done. Play
story and free roam in any mix; Gemini labels each moment.

Check `/recordings/state/attention.txt` if posts stop: the agent writes there
when a site wants a sign-in, a CAPTCHA or a verification, then waits. Fix it in
the browser web desktop; the next run carries on. Run logs are
`/recordings/state/agent-analyze.log` and `agent-post.log`.

## Known risks

- **Broadcast hijack is fragile.** It depends on a Twitch ingest host that still
  accepts unencrypted RTMP. A Twitch or PS5 change can end it with no fix on our side.
- **If worker-3 is down, the PS5 has no DNS**, so PSN and online play fail until
  it's back (or the PS5's DNS is set back to automatic).
- **Browser posting can be flagged.** Instagram's and TikTok's terms restrict
  automated access. Defaults stay low: 2 shorts per platform per day.
- **Claude Pro usage.** Browser driving is token-heavy. If runs hit the limit,
  lower the per-run caps in `agent/post.md` and `agent/analyze.md`.
- **Content rules** are applied in the cutter: spoiler moments never become
  shorts or titles, the ending is never published, a graphic moment never opens
  a video (YouTube pays no ads on graphic violence in the first 7 seconds), and
  story episodes keep cutscenes inside gameplay (Rockstar removes cutscene-only
  compilations).
