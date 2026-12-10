# content-pipeline — gameplay recordings to YouTube, TikTok and Instagram, hands-off

You press **Broadcast** on the console when you start playing. Everything after
that runs on the cluster: the session is recorded, Gemini (through its website,
on your Gemini Pro plan) picks the moments, ffmpeg cuts the videos, and Claude
(Claude Code on your Claude Pro plan) posts them through a real browser. No
platform APIs, no third-party posting tools. The game is a setting (`GAME`,
GTA 6 today), so nothing here is tied to one title.

```
PS5 ──Broadcast (RTMP)──▶ content-capture ──▶ /recordings/incoming
  ▲ DNS: Twitch ingest = worker-3                │
  └────────── dnsmasq ◀──────────────────────────┘
                                                 ▼
        content-cutter (CronJob, every 10 min): raw MP4 → 720p proxies
                                                 ▼
  content-agent 01:00 + 04:00: Claude → browser "social" → gemini.google.com → moments JSON
                                                 ▼
        content-cutter: shorts (9:16) · story episodes · free-roam compilations
                        · weekly best-of · raw session deleted
                                                 ▼
  content-agent 18:00: Claude → browser "social" → YouTube Studio, TikTok, Instagram
                        → each video deleted once it is on every platform
```

## Moving parts

| Piece | File | What it does |
|---|---|---|
| Fake Twitch | `manifests/capture.yaml` | dnsmasq answers Twitch ingest names with worker-3's IP; nginx-rtmp records each broadcast. hostPorts 53 and 1935 on `k3s-worker-3` only. |
| Cutter | `manifests/cutter-cronjob.yaml`, `processor/process.py` | Remux, 55-min 720p proxies for Gemini, then cuts from the moment lists. Deletes each raw session once cut. |
| Agent | `manifests/agent.yaml`, `agent/*` | Claude Code on a schedule, driving a browser from the `browsers` app over MCP. |
| Code | `manifests/configmap.yaml` | **Generated.** Run `python3 gen-configmap.py` after editing `processor/` or `agent/`. |

## Storage: nothing kept longer than needed

- Raw session: until it has been analysed and cut, normally the next night.
- Proxies for Gemini: deleted with the raw session.
- Weekly pool: the best ~12 moments of each session as small clips, deleted once
  that week's best-of is built (Wednesday of the following week).
- Finished videos: deleted after they are posted to every platform; the ledger
  `/recordings/state/posted.json` keeps the record.

Expected peak is about 20 GB; the volume is 50Gi.

## One-time setup

1. **Browser.** Merge the `browsers` app first. At `https://browsers.in.neovara.uk`
   create a browser named `social` with "Keep sign-ins" on, open its desktop, and
   sign in to gemini.google.com, studio.youtube.com, tiktok.com and instagram.com.
2. **Check disk.** 50Gi on worker-3's HDD Longhorn, shared with Immich.
3. **Claude token in SSM**, then force ESO to sync:
   ```sh
   claude setup-token   # on your Mac; prints a long-lived Pro-plan token
   aws ssm put-parameter --type SecureString \
     --name /neovara/homeinfra/content-pipeline/claude-oauth-token --value '<token>'
   kubectl annotate externalsecret -n content-pipeline content-agent-claude force-sync=$(date +%s) --overwrite
   ```
4. **PS5:** sign in to Twitch (Settings > Users and Accounts > Linked Services),
   then Settings > Network > Set Up Internet Connection > your Wi-Fi > Advanced
   Settings > DNS Manual: primary **192.168.1.24**, secondary **192.168.1.24**.
   The same address twice on purpose: a public secondary would occasionally send
   a broadcast to the real Twitch, live.
5. **Test:** a 2-minute Broadcast, then
   `kubectl logs -n content-pipeline deploy/content-capture -c rtmp` should show a
   publish and `/recordings/incoming` an `.flv`. If the PS5 says it can't connect,
   the plain-RTMP Twitch endpoint this relies on is gone (see below).

## Daily use

Press Broadcast (Twitch) when you start playing, stop it when you're done. Mix
story and free roam freely; Gemini labels each moment.

If posts stop, read `/recordings/state/attention.txt`: the agent writes there when
a site wants a sign-in, a CAPTCHA or a verification, then waits. Fix it in the
`social` browser's desktop; the next run carries on. Run logs are
`/recordings/state/agent-analyze.log` and `agent-post.log`.

## Known risks

- **Broadcast capture is fragile.** It depends on a Twitch ingest host that still
  accepts unencrypted RTMP. A Twitch or PS5 change can end it with no fix on our side.
- **If worker-3 is down, the PS5 has no DNS**, so PSN and online play fail until
  it's back (or the PS5's DNS is set back to automatic).
- **Browser posting can be flagged.** Instagram's and TikTok's terms restrict
  automated access. Defaults stay low: 2 shorts per platform per day.
- **Claude Pro usage.** Browser driving is token-heavy. If runs hit the limit,
  lower the per-run caps in `agent/post.md` and `agent/analyze.md`.
- **Content rules** are applied in the cutter: spoiler moments never become
  shorts or titles, a graphic moment never opens a video (YouTube pays no ads on
  graphic violence in the first 7 seconds), and story episodes keep cutscenes
  inside gameplay (Rockstar removes cutscene-only compilations).
