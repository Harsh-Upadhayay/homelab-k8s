# INC-2026-012: `pve-dell`'s USB SSD keeps dropping off the bus, and the host stayed down until someone power-cycled it

## Incident metadata

| Field | Value |
| --- | --- |
| Date | 2026-11-02 (recurred 2026-11-22) |
| Severity | SEV-2 |
| Status | Mitigated: the host now reboots itself on failure (PR #114). The trigger (why the SSD drops off USB) remains open |
| Systems | `pve-dell` (Dell Latitude 5450, Proxmox 7.0.12-1-pve), its USB SSD `sda` (Buffalo SSD-PUT, UAS), `k3s-worker-1`, devbox VM 102, Longhorn single-replica volumes, `pve-asrock` quorum |
| Start | Outage 1: 2026-11-02 13:17 JST (last line written to the `pve-dell` journal). Outage 2: 2026-11-22 ~06:36 JST (first UAS command abort in pstore) |
| End | Outage 1: 2026-11-16 ~19:20 JST (cluster resumed after a power-cycle at 18:50). Outage 2: host back 2026-11-29 22:33 JST; apps stayed down until 2026-11-30 ~13:20 JST because of [INC-2026-013](./INC-2026-013-apparmor-stacking-gosu-hang-kernel-7.0.0-43.md) |
| Duration | Outage 1 ≈ 14 days 6 hours; outage 2 ≈ 7 days 16 hours to host recovery. Both were bounded by when someone could physically reach the laptop, not by repair work |
| Detection | Outage 1: the user found the cluster unreachable that evening. Outage 2: noticed the same morning. No alert reached a human; Alertmanager still routes everything to the null receiver (#92) |
| Data impact | No loss, verified. After outage 1 all 22 Longhorn replicas showed no `failedAt`, and every volume came back `attached/healthy` when its consumers started. Unpushed aws-cost-bot commits from 10-31 to 11-02 were found intact on the devbox VM disk. After outage 2 the same 18 volumes returned `attached/healthy`. The ext4 root of `pve-dell` aborted its journal on 11-22 and was repaired by the reboot's journal replay; nothing on it is irreplaceable |

## Executive summary

`pve-dell` runs entirely from one external USB SSD: the Proxmox root filesystem, swap, and the thin
pool holding `k3s-worker-1` and the devbox VM (ADR-0022 forbids the internal NVMe). Twice in November
that SSD stopped responding on the USB bus. Each time the host was lost, and with it every Longhorn
volume whose only replica lived on `k3s-worker-1` (ADR-0051), so Immich, Nextcloud, job-hunt and the
devbox went down. A power-cycle restores the disk every time, but nothing performed one: the
kernel was configured to wait forever after a panic (`kernel.panic=0`). Each outage therefore lasted
until the user could physically reach the laptop: 14 days, then about 8. The boot history shows 7
such failures since July. The 11-22 failure left a complete kernel log in the firmware's persistent
store (pstore), which established the mechanism. The host now panics on a hung disk and resets itself
30 seconds after any panic.

## Impact

- **Applications.** Everything whose single Longhorn replica was on `k3s-worker-1`: Immich (database),
  Nextcloud (database and main volume), job-hunt (MySQL, Redis), Kiroku, Audiobookshelf
  config/metadata/podcasts, Grafana, the in-cluster registry, and the `ais-*`/sideby/devbox workloads.
  Down for both outage windows.
- **Workstation.** The devbox VM (102) was unavailable. During outage 1 a temporary VM (104) was built on
  `pve-asrock` so work could continue; during outage 2 the same VM was reused for pwm.
- **Control plane (outage 1 only).** After the Dell left, Alloy was rescheduled onto `k3s-worker-3`. Held
  at its 256Mi limit, it re-read its own binary from disk about 280 MB/s, which saturated `pve-asrock`'s SSD
  under etcd. k3s on `k3s-server-1` restarted 8 times before Alloy was stopped (I/O pressure 96% → 0.5%).
- **Redundancy.** The two-node Proxmox cluster lost quorum whenever `pve-asrock` was alone. An
  unrelated `pve-asrock` reboot at 21:11 on 11-02 left its VMs stopped until `pvecm expected 1`.
- **Not affected.** `k3s-server-1`/etcd data, volumes with replicas on `k3s-worker-3`, and the
  Cloudflare tunnel path for services whose data lived on `k3s-worker-3`.

## Detection

The first signal of each failure was the host's own journal stopping. That signal can't leave the host,
because the journal lives on the failing disk. Prometheus would have fired `KubeNodeNotReady` within
minutes, but Alertmanager still discards every alert (#92, open since INC-2026-009). Both outages were
found by a human noticing broken services. An external check, such as an uptime probe from outside the
LAN against `pve-dell`'s tailnet address or a Healthchecks-style dead-man ping from the host, would
have caught both within minutes.

## Timeline

All times JST. "(pstore)" means the event comes from the kernel log saved in EFI variables at panic
time; its timestamps are seconds since boot, converted using the 2026-11-16 18:50:18 boot time.

| Time | Event |
| --- | --- |
| Jul–Sep | Five earlier unclean ends of a `pve-dell` boot (`last -x`: Jul 23 ×2, Aug 15, Aug 28, Sep 12), uptime 5 minutes to 23 days. Not all are confirmed SSD failures: Jul 23 was the day `pve-asrock` joined the cluster, so those two may have been deliberate resets. The Sep 12 one is [INC-2026-010](./INC-2026-010-pve-dell-outage-single-replica-workbench-outage.md), whose root cause stayed open |
| **11-02 13:17** | Last line written to `pve-dell`'s journal. Disk writes stop persisting |
| 11-02 13:46–13:53 | Longhorn marks the replicas served from `k3s-worker-1` failed |
| 11-02 14:49 | `pve-dell` leaves corosync membership; `k3s-worker-1` and devbox VM 102 disappear. k3s on `k3s-server-1` begins crash-looping (8 restarts), later traced to Alloy thrashing `pve-asrock`'s SSD |
| 11-02 21:11 | `pve-asrock` is rebooted from an SSH session. Alone it has 1 of 2 votes, so it is not quorate and its `onboot` VMs stay stopped |
| 11-02 evening | User reports the cluster unreachable. Quorum override `pvecm expected 1`; VMs 100 and 103 started; stuck pods force-deleted |
| 11-02 → 11-03 | Alloy scaled to 0 (k3s stabilises). At the user's direction every workload except aws-cost-bot dev is paused with `neovara/paused-*` annotations; Argo CD paused first so self-heal can't undo it. Temporary VM 104 built on `pve-asrock` |
| 11-11 | VM 104 runs out of memory (4 GiB); resized to 12 GiB with `k3s-worker-3` cut to 12 GiB to stay inside ADR-0020 |
| **11-16 18:50** | User power-cycles `pve-dell`; the SSD enumerates normally, no I/O errors. Quorum returns |
| 11-16 ~19:00–19:20 | Alloy limit raised to 512Mi (PR #109); `resume-cluster.sh` restores replicas; all 22 replicas found intact; 24 Argo apps Synced/Healthy |
| 11-22 06:31–06:33 | `pvestatd` status updates slow to 9–20 s, the last lines the journal writes |
| **11-22 ~06:36:18** | (pstore) Six in-flight writes to `sda` aborted after 86 s (`uas_eh_abort_handler`); UAS device reset succeeds |
| 11-22 ~06:36:29 | (pstore) `Test Unit Ready` times out; second reset starts |
| 11-22 ~06:36:35–06:37:14 | (pstore) `xhci_hcd: Timeout while waiting for setup device command`; `usb 4-1: device not accepting address 2, error -62` ×4 |
| 11-22 ~06:37:14 | (pstore) `uas_eh_device_reset_handler FAILED err -19`; `sd 0:0:0:0: Device offlined`; `USB disconnect`. Root (`dm-1`) aborts its ext4 journal and remounts read-only; `Read-error on swap-device` |
| 11-22 ~06:37:15 | (pstore) `Kernel panic - not syncing: Attempted to kill init! exitcode=0x0000000b`. `kernel.panic=0`, so the machine stays halted |
| 11-22 morning | Quorum override again; `k3s-worker-3` cut to 16 GiB, VM 104 restarted at 8 GiB for pwm work. Longhorn volumes on `k3s-worker-1` faulted; dependent pods stuck `ContainerCreating` (Multi-Attach) |
| **11-29 22:33** | `pve-dell` power-cycled. `systemd-pstore` archives the panic log to `/var/lib/systemd/pstore/1795297027` and `…028` |
| 11-30 ~12:58 | Responder finds Dell, quorum and Longhorn healthy, but databases crash-looping: a separate fault, INC-2026-013 |
| 11-30 ~13:15 | Panic log read from pstore; mechanism established |
| 11-30 ~14:15 | Reboot-on-failure sysctls applied to `pve-dell` (PR #114) |

## Technical root cause

### Vocabulary

Analogy used throughout: the laptop is an office, and the USB SSD is its only filing cabinet, wheeled
in through a doorway (the USB port).

- **USB host controller (xHCI).** The doorman. Every request to a USB device goes through it, and it
  gives each newly arrived device an address so requests can find it.
- **UAS (USB Attached SCSI).** The fast protocol the SSD speaks through the doorway. It allows many
  requests in flight at once. The older protocol, BOT (`usb-storage`), allows one at a time.
- **Device reset / re-addressing.** When requests stop coming back, the kernel asks the doorman to
  reset the cabinet and give it a fresh address. Error `-62` (ETIME) means the cabinet never answered.
- **Offlined device.** After failed resets the kernel declares the cabinet gone. Every later request
  fails immediately with an I/O error.
- **Swap.** Overflow space on the disk for memory pages that don't fit in RAM. Paper put back in the
  cabinet because the desk is full.
- **PID 1 (init, systemd).** The first process. The kernel cannot run without it; if it dies, the kernel
  panics ("Attempted to kill init!").
- **Kernel panic and `kernel.panic`.** A panic is the kernel stopping because it can't continue
  safely. `kernel.panic=N` makes it reset the machine N seconds later; `0` means sit there forever.
- **Hung task (`khungtaskd`).** A kernel watcher that flags any task waiting on I/O longer than
  `hung_task_timeout_secs`. `hung_task_panic=1` turns that flag into a panic.
- **pstore (`efi_pstore`).** A small area of firmware (EFI variable) storage that survives a reset. On
  a panic the kernel writes its last log lines there; `systemd-pstore` copies them to
  `/var/lib/systemd/pstore/` on the next boot. A logbook kept outside the office.

### Causal chain (outage 2, confirmed from pstore)

1. The SSD stopped completing writes. Six writes sat 86 s before the kernel aborted them.
2. A UAS reset briefly succeeded; then the SSD stopped answering even the doorman. The xHCI controller
   could not re-address it (`error -62` four times), the reset handler failed, and the kernel offlined
   `sda` and logged a USB disconnect.
3. Everything on that one disk failed at once: the root filesystem aborted its journal and went
   read-only, the VM thin pool's writes were lost, and swap reads failed.
4. PID 1 touched a swapped-out page, the read failed, and it died with SIGSEGV (`exitcode=0x0000000b`).
   The kernel panicked.
5. `kernel.panic=0`: the halted kernel never reset the machine. The only way out was a physical
   power-cycle, which first happened 7 days later.

Outage 1 had no panic log in pstore. Its signature differs: the journal stopped at 13:17, but the host
kept talking to corosync until 14:49. That fits a disk that **stalled without being offlined**: tasks
pile up in I/O wait, and nothing panics. It is the second failure mode, and the hung-task panic now
covers it.

### What is still unknown (hypotheses, not findings)

Why the SSD stops answering is not established. Candidates, in rough order of how testable they are:

- **The UAS path on this bridge chip.** UAS resets that succeed once and then fail are a common
  signature of flaky UAS firmware. Forcing BOT (`usb-storage.quirks=<vid>:<pid>:u`) is the standard
  test, at some throughput cost.
- **USB link power management.** "Timeout while waiting for setup device command" also appears with
  LPM transitions; the `k` (no-LPM) quirk tests this.
- **Heat.** The same panic log shows `CPU5: Package temperature/speed normal (total events = 1276668)`
  at ~56 h uptime: over a million thermal-throttle events. A hot laptop chassis, and its USB port,
  is plausible but unproven.
- **The SSD or cable itself.** No SMART data available (`smartctl` not installed on the host).

## Contributing factors

- **One disk holds everything** (ADR-0022): root, swap and VM storage share the USB SSD, so a
  data-disk failure is also an OS failure.
- **Swap on the failing disk** turns "disk gone" into "PID 1 dead", converting a recoverable
  situation into a panic.
- **`kernel.panic=0`** (the default) left a panicked host halted for days. The single biggest
  contributor to duration.
- **Single-replica Longhorn volumes** (ADR-0051) make a node loss an application outage rather than a
  degradation. Already tracked in INC-2026-010.
- **No alert delivery** (#92) and no off-host liveness check.
- **Two-node Proxmox cluster.** `pve-asrock` alone is not quorate, so a reboot of the healthy host
  during the outage (11-02 21:11) also stopped its VMs until the override.
- **No remote power control** for the laptop.

## Resolution and recovery

- Both outages ended with a physical power-cycle of `pve-dell`. The SSD enumerated cleanly each time
  (`dmesg` shows no I/O errors on the new boot).
- Outage 1: cluster resumed from the pause annotations (`resume-cluster.sh`), Alloy's limit raised
  (PR #109) before resume, and replica health verified (no `failedAt` on any of 22 replicas).
- Outage 2: host returned on 11-29. Application recovery was then blocked by INC-2026-013 until
  2026-11-30 ~13:20.
- Prevention applied 2026-11-30 (PR #114, `ansible/roles/proxmox_hw_dell/tasks/hang_reboot.yml`):
  `kernel.panic=30`, `kernel.hung_task_panic=1`, `kernel.hung_task_timeout_secs=300`,
  `kernel.hung_task_check_interval_secs=60`, persisted in `/etc/sysctl.d/60-dell-reboot-on-hang.conf`
  and verified live with `sysctl`. A daily scheduled reboot was considered and rejected: one failure came
  5 minutes after boot, and a userspace reboot cannot run once the root disk is hung.

## What went well

- `efi_pstore` was already active, and `systemd-pstore` preserved the full panic log. It turned months
  of "the Dell just dies" into a confirmed mechanism.
- Pausing everything except the one workload that mattered, with `neovara/paused-*` annotations
  recording original state, made the 14-day degraded period workable and the resume mechanical.
- Argo CD was paused **first**, so self-heal could not fight the pause.
- No data was lost in either outage.

## What did not go well

- Seven outages before the panic behaviour was examined. The INC-2026-010 action "determine why
  `pve-dell` stopped" stayed open for two and a half months.
- Recovery depended entirely on physical presence (the user was away for ~20 days in outage 1).
- Alerts still go nowhere (#92).
- Responder friction: a rejected tool call had already executed (it stopped VM 104), unnoticed for about
  15 minutes; and the temporary VM ran out of memory under VS Code Remote plus RAM-backed `/tmp`.

## Where we got lucky

- The SSD came back on every power-cycle. A permanently dead disk would have meant reinstalling
  Proxmox and losing every single-replica volume on `k3s-worker-1`.
- The unpushed devbox work and all Longhorn replicas survived abrupt power loss without filesystem damage.
- The control plane was on `pve-asrock` (ADR, 2026-08-17 move), so etcd survived both outages.

## Corrective and preventive actions

| Priority | Action | Owner | Status | Completion evidence |
| --- | --- | --- | --- | --- |
| P0 | Reboot `pve-dell` automatically on panic and on a hung disk | Harsh | Done | PR #114; `sysctl kernel.panic kernel.hung_task_panic kernel.hung_task_timeout_secs kernel.hung_task_check_interval_secs` on `pve-dell` → `30 1 300 60` (2026-11-30) |
| P1 | Confirm the auto-reboot actually recovers the SSD (a warm reset, not a power-cycle). At the next unexplained `pve-dell` reboot, check `/var/lib/systemd/pstore/` and that `sda` enumerated | Harsh | Open | A pstore record from a later failure, followed by a boot with the VMs autostarted and no manual action |
| P0 | Route Alertmanager to a human (#92) | Harsh | Open | A deliberately-failed test alert arrives |
| P1 | Add an off-host liveness check for `pve-dell` (dead-man ping or external probe) | Harsh | Open | Alert fires when the host is deliberately shut down |
| P1 | Test BOT instead of UAS for the SSD (`usb-storage.quirks=<vid>:<pid>:u`, optionally `k` for no-LPM) | Harsh | Open | Quirk in the kernel cmdline via the `proxmox_hw_dell` role; `lsusb -t` shows `Driver=usb-storage`; failure-free period longer than the 49-day maximum seen so far |
| P2 | Investigate thermal throttling on `pve-dell` (1.27M package temperature events) | Harsh | Open | Temperature data, plus a cooling change if warranted |
| P1 | Give critical databases (immich-postgres, nextcloud-db, job-hunt mysql) a second replica on `k3s-worker-3` (per ADR-0051's per-volume model; overlaps the INC-2026-010 action) | Harsh | Open | `spec.numberOfReplicas: 2` with replicas on both workers, promoted with consumers scaled to 0 |
| P2 | Runbook: while one Proxmox node is down, don't reboot the other without planning `pvecm expected 1` | Harsh | Open | Runbook under `docs/runbooks/` |
| P1 | Revert the outage-2 workarounds: stop VM 104 (8 GiB), restore `k3s-worker-3` to 24 GiB | Harsh | Open | `qm list` on `pve-asrock`: 103 at 24576, 104 stopped; allocation 28/31 GiB |

## Lessons and review questions

- **A panic you never see looks exactly like a hang.** Seven "hangs" were at least partly halted
  panics. `kernel.panic=0` is a sensible desktop default and a bad server default.
- **Logs on the failing disk die with it.** pstore exists for exactly this, and it was already working.
  Check `/var/lib/systemd/pstore/` after every unexplained reboot.
- **Choose recovery that doesn't need the broken component.** A scheduled reboot needs the root disk;
  a kernel panic reset needs nothing.
- Review questions:
  - Why does the kernel panic when PID 1 dies, while any other process can die freely?
  - What exactly does UAS change compared with BOT, and why would a bridge chip handle one worse?
  - With `hung_task_timeout_secs=300`, what is the worst-case time from a stall to a running host
    again, including VM boot and Longhorn reattachment?
  - Which other hosts in this lab still have `kernel.panic=0`?

## Evidence

- Panic log: `pve-dell:/var/lib/systemd/pstore/1795297027/001/dmesg.txt` and `…/1795297028/001/dmesg.txt`
  (Panic#1 parts 1–19).
- Boot history: `last -x reboot` and `journalctl --list-boots` on `pve-dell`.
- 11-02 journal: corosync membership change at 14:49 on `pve-asrock`; `k3s.service` failures on
  `k3s-server-1` from 14:49.
- PRs: #109 (Alloy limit), #114 (reboot on failure).
- Related: [INC-2026-010](./INC-2026-010-pve-dell-outage-single-replica-workbench-outage.md),
  [INC-2026-013](./INC-2026-013-apparmor-stacking-gosu-hang-kernel-7.0.0-43.md), ADR-0020, ADR-0022, ADR-0051.
