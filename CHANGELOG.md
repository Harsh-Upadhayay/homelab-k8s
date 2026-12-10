# Changelog

Loosely follows [Keep a Changelog](https://keepachangelog.com/). Dates are when a change actually landed in this repo, not when the underlying infrastructure step happened by hand (those are tracked in [GUIDE.md](./GUIDE.md)'s phase list and [ROADMAP.md](./ROADMAP.md)).

## [Unreleased]

### Changed
- Moved the `k3s-server-1` control-plane VM from `pve-dell` to `pve-asrock`'s
  internal motherboard SSD (issue #49), closing the long-standing placement gap
  where every node lived on the Dell and a laptop outage was a whole-cluster
  outage. The move was an offline `qm migrate --with-local-disks` (9m36s, ~60GiB
  at ~111-113 MB/s) that preserved the VM's identity end to end: same VMID 100,
  same IP `192.168.1.21`, same Tailscale identity, embedded etcd intact. The
  `bpg/proxmox` provider picked up the corrected `node_name` on refresh and
  proposed no changes, so Terraform never proposed replacing the control plane;
  `apply -refresh-only` recorded it as `0 added, 0 changed, 0 destroyed`.
  Three preparation steps made it fit. ASRock's `local-lvm` thin pool grew from
  53.93GiB to 74.68GiB by claiming 14.75GiB of already-unallocated VG space plus
  ~6GiB freed by shrinking a verified-unused 8G swap LV to 2G. The source disk
  got `discard=on` and an `fstrim`, which reclaimed 47.9GiB and dropped its
  host-side thin allocation from 63.47% to 18.50% — that governs how much lands
  *allocated* on the destination, though not how much crosses the wire, since
  `qm migrate` streams the whole 60GiB volume regardless. And `k3s-worker-3` gave
  up 4GiB of RAM (28,672MB → 24,576MB) so the destination host would not be
  overcommitted; `k3s-server-1` kept its 4096MB deliberately, being the VM with
  the least slack and the one whose OOM kill would take etcd down with it.
  Verification after the move was green across nodes, all 19 Argo CD
  Applications, Longhorn volumes, CoreDNS, and both the public and private
  ingress paths. Two limits are worth stating plainly, because the move is easy
  to over-read: it does **not** create etcd HA (`k3s-server-1` is still the sole
  server), and it does **not** yet buy Dell-outage continuity — critical Longhorn
  replicas still need healthy ASRock copies, and `kubectl` still reaches the API
  through the Tailscale operator pod, which runs on `k3s-worker-1` on the Dell.
  Both are tracked as follow-ups.
- Replaced the duplicated worker-1/worker-3 Terraform resources with one
  parameterized `for_each` worker lifecycle while preserving VM IDs through
  state-address moves. Removed HDD provisioning from the ASRock hardware role:
  the common `proxmox_host` role now owns an explicit-only, host-parameterized
  LVM-thin bootstrap, while every guest continues through the same
  `longhorn_node` `/dev/sdb` to `/var/lib/longhorn` configuration.
- Completed issue #48's two-host storage convergence: evacuated and retired
  `k3s-worker-2`, assigned its Dell CPU/RAM/storage budget to `k3s-worker-1`,
  expanded that worker's Longhorn filesystem, and converted the ASRock 1.4 TiB
  passthrough HDD from the temporary recovery partitions to a separate
  Proxmox-managed LVM-thin datastore. All volumes now use one data copy by
  default; the large Immich, Audiobookshelf, and Nextcloud-data volumes live on
  ASRock. Ansible owns the guarded host initialization, guest filesystem, and
  mount-before-k3s ordering; Terraform owns the final two-worker VM topology.
- Corrected Loki chart 7.x persistence placement under `singleBinary`, replacing
  the disposable worker-local log PVC with the declared Longhorn-backed claim.
- Completed the post-Proxmox Immich recovery on `k3s-worker-3`: Longhorn reassociated the retained
  disk and replica by UUID, the application returned `Synced/Healthy`, the saved database baseline
  matched, and a 56,799-path live snapshot had zero missing files. After proving no storage or
  workload dependency remained, removed the obsolete `k3s-worker-migration` Kubernetes/Longhorn
  objects and stale node-bound pod records. `/dev/sdb1`, worker-2 retirement, HDD convergence, and
  the control-plane move remain separate deferred work.
- Refactored Ansible around lifecycle ownership: host-local Proxmox policy,
  cluster-wide identity, hardware safeguards, shared host Tailscale, k3s
  prerequisites, and Longhorn worker storage now have cohesive roles.
  Secret-dependent and disruptive operations are explicit-only; ASRock validates the
  tested module checksum; Terraform ACLs self-heal independently; k3s version
  pins now converge upgrades instead of only guarding binary existence.
- Created the live two-node Proxmox cluster `neovara` on `pve-dell` and joined the empty `pve-asrock` over the stable LAN. Both nodes are quorate and retain the existing Dell VM inventory and cluster-wide Terraform identity. ASRock's ABI-specific `7.0.2-6-pve` NIC workaround is now protected by APT holds on the default-kernel meta packages and exact installed signed-kernel package; the recovery and migration docs prohibit removing those holds until a replacement patched module passes physical testing.
- Recorded the physical Proxmox installation's recovery-image v1 first-boot gap and proven repair: the installer path used the patch, but the installed initramfs selected the parallel stock e1000e module; Secure Boot then rejected a manual unsigned-module load. The recovery docs now require the correct ASRock Secure Boot setting, deterministic stock-module removal for v1, `depmod`/initramfs regeneration, a controlled reboot, and journal/link/UI verification. They also correct the invalid sysfs parameter check and require future images to pass a complete install plus first-reboot test.
- Accepted ADR-0049 for the workstation rebuild and future physical-host lifecycle: create one Proxmox cluster on `pve-dell`, join the empty workstation before provisioning guests, use one Terraform provider/token with per-VM `node_name`, accept the temporary two-node read-only-on-quorum-loss limitation, and add a third physical node in one to two months. The Immich runbook now also records the preferred later move of the existing `k3s-server-1` VM, the Longhorn replicas required for Dell-outage continuity, and the clean `pve-dell` retirement sequence.
- Reconciled the documentation with the current three-VM baseline, completed GitOps/observability layers, Tailscale Operator adoption, blue/green Rollouts exercise, and the post-Proxmox Immich disk-UUID recovery plan. Updated moved manifest paths and removed stale instructions that referenced deleted files or passed OAuth credentials as Helm values. Historical migration checkpoints remain dated and explicitly point to the current runbooks where their old status has since changed.

### Fixed
- Closed the `k3s-worker-3` gap in issue #29's Tailscale work: the node had no
  `tailscaled` at all and was reachable only over the LAN, so Ansible could not
  manage it from any off-LAN tailnet device. Joined it through the existing
  shared `tailscale_host` role and restored its MagicDNS inventory address, so
  every host in `inventory.ini` is once again addressed uniformly.

### Added
- **content-pipeline: hands-off gameplay clip pipeline**
  (`k8s/apps/homelab/content-pipeline/`) — console Broadcast is DNS-redirected
  to an in-cluster nginx-rtmp recorder (hostPorts 53 and 1935 on `k3s-worker-3`,
  the one deliberate exception to the Tunnel/Tailscale-only entry rule, because
  the PS5 speaks raw RTMP and is not on the tailnet). A CronJob cutter makes
  Gemini-sized proxies and turns moment lists into shorts, story episodes,
  free-roam compilations and a weekly best-of, deleting each raw session once
  cut. A Claude Code agent drives a browser from the `browsers` app over MCP to
  analyse on gemini.google.com and post through the YouTube, TikTok and
  Instagram websites, deleting each video once posted. Game name is a setting.
  Draft; untested on the live cluster.
- **browsers: desktop type** — the manager can now also create `d-<name>`
  instances: a full Webtop Ubuntu desktop with screen control for AI agents
  (Pelorus bridged to MCP by `manager/desktop_mcp.py`), an optional agent
  shell, packages installed at start and a 20Gi home volume. Browser instances
  are unchanged. Also removes a `__pycache__` file committed by mistake.
- **browsers: on-demand browser instances** (`k8s/apps/homelab/browsers/`) — a
  tailnet-only page at `browsers.in.neovara.uk` creates and deletes Chromium
  instances, each with a web desktop, a Playwright MCP endpoint for AI agents
  (tailnet and in-cluster), and a file drop for uploads. The manager's Role is
  limited to the `browsers` namespace; instances are runtime objects, not in git.
- **INC-2026-002: stale Longhorn snapshot attachment tickets** — records the
  maintenance near miss where two fully purged Snapshot resources retained
  controller tickets and blocked the worker-deletion gate. The review preserves
  the zero-replica/engine/attachment/orphan invariant, documents the narrowly
  verified finalizer remediation, and tracks the separate historical
  uppercase-snapshot-name log noise without claiming it as root cause.
- **Blameless incident-review practice and first report** — added an SRE-style incident index,
  severity model, reusable template, and INC-2026-001 for the Longhorn stale mount-namespace
  failure encountered during Immich activation. The report separates impact, root cause,
  contributing factors, recovery, and owned preventive actions; the Immich runbook now enforces
  mount-before-k3s ordering and documents the narrow instance-manager recovery branch.
- **Proxmox VE 9.2-1 I219-V recovery installer release package** — documents the unofficial `proxmox-ve_9.2-1-i219v-recovery.iso` built for the workstation's Intel `8086:15b8` NVM-checksum failure. The release integrates an unsigned, non-writing `allow_bad_nvm=1` e1000e workaround into the early initrd, live installer, and installed `7.0.2-6-pve` kernel package. Added the exact source patch, pinned build manifest and checksums, boot/verification/upgrade/rollback guidance, validation evidence, and the complete chronological recovery log under `docs/troubleshooting/`; the 1.7 GB ISO is a release asset and is not committed to Git.
- **Longhorn distributed block storage is live (v2.0's first phase)** — chart `longhorn/longhorn` 1.12.0 pinned, installed into the upstream-conventional `longhorn-system` namespace (a custom namespace was verified workable via `helm template` — zero hardcoded refs — then rejected for the permanent doc/tooling friction, ADR-0032). The disks were already waiting: ADR-0021's per-worker ext4 data disks mounted at `/var/lib/longhorn` needed zero changes. Data-replica policy is two StorageClass tiers — `longhorn` (1 copy, dev) and `longhorn-replicated` (2 copies, hard-anti-affine across the workers, prod) — because a PVC has no replica field of its own and pod replicas ≠ data replicas (ADR-0030); neither class is the cluster default, dodging k3s's local-path manifest-reapply gotcha (ADR-0031). Longhorn's own control path is trimmed to homelab scale (CSI sidecars and UI at 1 replica — leader-election HA nobody's paying for here). The auth-less UI is Tailscale-only at `https://longhorn.in.neovara.uk` via the standard internal IngressRoute pattern (ADR-0033). The `longhorn_node` Ansible role ensures the worker data mount, `iscsid`, and `nfs-common`. Smoke-tested end to end: PVC on the prod tier → busybox pod wrote and read back data → UI showed the volume Healthy with one replica per worker → pod deleted and re-created, data survived rescheduling; PVC deletion confirmed as the actual data-deletion step (`k8s/longhorn/`).
- **Internal access path is live (Phase 12 Part C)** — `https://whoami.in.neovara.uk` works from tailnet devices only, with a real Let's Encrypt cert, completing the cluster half of ADR-0018 and putting the Phase 10 wildcard cert into actual service. Three manifests: a third Traefik Service claimed by the Tailscale Operator (`loadBalancerClass: tailscale`, hostname pinned to `traefik-internal` — `k8s/traefik/manifests/tailscale-service.yaml`), a default `TLSStore` wiring `internal-wildcard-tls` in as Traefik's default cert so any IngressRoute's empty `tls: {}` serves it cross-namespace (`k8s/traefik/manifests/tlsstore.yaml`), and an internal IngressRoute for whoami (`k8s/example-app/ingressroute-internal.yaml`). DNS is one grey-cloud wildcard CNAME `*.in.neovara.uk → traefik-internal.<tailnet>.ts.net` — discovered en route that the public ts.net record is never published (NXDOMAIN); resolution works because Tailscale's quad-100 resolver patches the CNAME's A record from its own live state, so resolve==reach and rebuilds self-heal (ADR-0029). Verified end to end from a tailnet Mac (TLS `CN=*.in.neovara.uk`, HTTP/2 200) plus the negative test: off-tailnet, the name doesn't resolve at all.
- Terraform (`terraform/`) provisioning `k3s-server-1` (control plane) and `k3s-worker-1`/`k3s-worker-2` (workers) via the `bpg/proxmox` provider, cloned from a cloud-init template. Sizing takes nearly the whole host under a no-RAM-overcommit rule (ADR-0020); each worker carries a dedicated 280GB thin-provisioned data disk reserved for distributed storage (ADR-0021), formatted and mounted by the `longhorn_node` role. All node specs are passed explicitly via `terraform.tfvars` (declared total: 740G of the 816G pool, ~9% headroom kept against thin-pool exhaustion).
- A `terraform-api` tag in the `proxmox_cluster` role — idempotent bootstrap of the scoped `terraform@pve` API token via `pveum`, granting three independently-checked ACLs (VM at `/`, storage at `/storage/<pool>`, SDN network-attach at `/sdn/zones/localnetwork/<bridge>` — ADR-0004, ADR-0023, ADR-0024) after the first live `terraform apply` surfaced each gap in turn.
- **`k3s-server-1`, `k3s-worker-1`, and `k3s-worker-2` are live** — Phase 3 complete, all three VMs cloned, booted, and reachable at their static IPs via cloud-init.
- **The k3s cluster itself is live** — Phases 4-6 and 7 complete. All three nodes `Ready`, `k3s-server-1` confirmed running real embedded etcd (`control-plane,etcd` role, manual snapshot save/list verified), control-plane taint confirmed, worker data disks confirmed formatted and mounted at `/var/lib/longhorn` (label `k3s-data`).
- **Helm installed (Phase 8), Tailscale Kubernetes Operator live (Phase 12 Part B)** — `kubectl` now works from any device on the tailnet (confirmed from a second physical machine), through the Operator's API server proxy, with zero exposed ports on the LAN or internet. Required a 3-scope OAuth client (Devices Core + Auth Keys + Services — ADR-0025) and an explicit `ClusterRoleBinding` granting the Tailscale-authenticated identity `cluster-admin` (ADR-0026, `k8s/tailscale/manifests/api-server-rbac.yaml`).
- **Cloudflare Tunnel is live (Phase 11)** — remotely-managed `cloudflared` connector (token from a Secret), egress locked by NetworkPolicy to exactly Traefik/DNS/Cloudflare-edge. Public path verified end-to-end (`https://whoami.neovara.uk` reaches Traefik with the same 404 as an in-cluster hit; nothing inbound opened on the router). Along the way: fixed the tunnel service target `:8000`→`:80` (Service port, not container port), added TCP 7844 to the netpol (http2 fallback), fixed a `namespaceSelector` `matchLabels` schema bug, and — hitting Cloudflare's free Universal SSL one-level-wildcard limit — switched public naming to specific first-level names during migration (ADR-0028, `k8s/cloudflared/`).
- **v1.0 platform validated — end-to-end verification complete (Phase 13).** Public path: `https://whoami.neovara.uk` → 200 with header-echo body, load-balancing confirmed across both whoami replicas; private path: `kubectl` over Tailscale confirmed working independently. The tunnel's public-hostname config silently failed to sync to cloudflared (dashboard edit never propagated — `kubectl logs -n cloudflare | grep 'Updated to new configuration'` proved the ingress JSON still held the stale `k8s.neovara.uk` entry); deleting and re-creating the hostname from scratch fixed it. Cleaned up the throwaway whoami app. The platform is now real, end to end.
- **cert-manager is live (Phase 10)** — installed via the OCI chart (`oci://quay.io/jetstack/charts/cert-manager`, `crds.enabled=true`) after confirming that's now upstream's recommended method over the legacy HTTP-repo + separate-CRD-manifest pattern. Staging + prod Let's Encrypt `ClusterIssuer`s (DNS-01 via Cloudflare) both Ready; issued a real browser-trusted wildcard cert for `*.in.neovara.uk` (staging-tested first, then flipped to prod) into `internal-wildcard-tls` in the `traefik` namespace. Removed a stale `email` field from the Cloudflare solver blocks (applies to API-Key auth, not the API-Token auth we use) and confirmed the ClusterIssuer secret-namespace rule against live docs (`k8s/cert-manager/`).
- **Traefik is live (Phase 9)** — installed `ClusterIP`-only via Helm, IngressRoute CRDs applied separately via server-side apply. Caught the chart's values schema had drifted since the guide was written (`ports.websecure.tls` → `ports.websecure.http.tls`, `service.type` → `service.spec.type` — the latter silently defaulting to `LoadBalancer` with no error); fixed `k8s/traefik/values.yaml` and pinned the chart version going forward (ADR-0027).
- Ansible roles `k3s_node`, `k3s_server`, `k3s_agent`, and `longhorn_node` — OS prerequisites, storage policy, and k3s bootstrap/join, driven by `ansible/site.yml`.
- Proxmox roles driven by `ansible/proxmox.yml` separate host-local repositories/maintenance, cluster-wide policy, shared Tailscale enrollment, and Dell/ASRock hardware safeguards.
- Kubernetes manifests for Traefik (ClusterIP-only ingress), cert-manager + Cloudflare DNS-01 ClusterIssuers, `cloudflared` (Cloudflare Tunnel) with a locked-down NetworkPolicy, the Tailscale Kubernetes Operator, and a `whoami` example app for end-to-end validation.
- `GUIDE.md` — full phase-by-phase build guide with the reasoning behind every architectural decision.
- `claude.md` — durable context and decisions for AI-assisted work in this repo.

### Removed
- SOPS + age secrets scaffolding (`.sops.yaml`, `secrets/`, the worked-example encrypted Secret manifest). Deferred by design for v1 — Kubernetes Secrets are created imperatively via `kubectl create secret` and are not committed to Git in any form for now. See `claude.md` and `ROADMAP.md`.
