# Incident reviews

This directory is the platform's append-only learning log for operational incidents and meaningful
near misses. It follows the blameless post-incident review style used by Site Reliability
Engineering teams: explain how the system behaved, why the available safeguards were insufficient,
how service was restored, and what will reduce recurrence. The purpose is learning, not fault.

Incident reviews are different from the other documentation:

- an **ADR** records why an architecture or policy was chosen;
- a **runbook** records how to perform or recover an operation;
- a **troubleshooting note** records reusable diagnostic knowledge;
- an **incident review** reconstructs one real event, its impact, evidence, and follow-up work.

## When to open an incident

Create a review when any of the following occurs:

- a user-facing service becomes unexpectedly unavailable or loses data;
- a recovery or migration crosses a data-loss boundary or requires manual intervention;
- automation produces an unintended infrastructure change;
- a control-plane, storage, network, security, backup, or restore safeguard fails;
- a near miss exposes a failure mode worth rehearsing, even when there is no impact.

Small, already-understood command mistakes do not need a review unless they reveal a systemic gap.

## Ritual

1. Stabilize the system and preserve evidence. Do not delay recovery to write the report.
2. Create `INC-YYYY-NNN-short-title.md` from [TEMPLATE.md](./TEMPLATE.md).
3. Separate observed facts from hypotheses. Use timestamps and exact error messages where useful,
   but never record credentials or other secrets.
4. State impact and data integrity explicitly. Do not infer "no data loss" from service recovery
   alone; record how it was verified.
5. Identify a root cause, contributing factors, and detection/recovery gaps. Avoid assigning blame
   to a person.
6. Give every corrective action an owner, status, and completion condition. Do not mark proposed
   work as complete.
7. Link the report from this index and from the affected runbook.
8. Revisit open actions before repeating the same class of operation.

## Severity

Severity reflects actual impact, not how alarming the symptoms looked.

| Level | Meaning in this homelab |
| --- | --- |
| SEV-1 | Irrecoverable data loss, major security compromise, or loss of the cluster/control plane with no tested recovery |
| SEV-2 | Extended outage of a critical service, control plane, or storage system; significant recovery risk; no confirmed irreversible loss |
| SEV-3 | Limited or short user-facing outage, failed migration step, or degraded redundancy requiring intervention |
| SEV-4 | Near miss or internal fault with no user-visible impact, retained because it teaches a reusable lesson |

## Index

| ID | Date | Severity | System | Summary | Status |
| --- | --- | --- | --- | --- | --- |
| [INC-2026-001](./INC-2026-001-longhorn-stale-mount-namespace.md) | 2026-07-24 | SEV-3 | Immich / Longhorn | Late storage mount left the instance-manager unable to see its engine binary | Resolved; prevention open |
| [INC-2026-002](./INC-2026-002-longhorn-stale-snapshot-attachment-tickets.md) | 2026-07-24 | SEV-4 | Longhorn / worker retirement | Purged snapshots left stale controller tickets that blocked safe node deletion | Resolved; prevention open |
| [INC-2026-003](./INC-2026-003-longhorn-rebuild-starved-etcd.md) | 2026-07-24 | SEV-3 | k3s / etcd / Longhorn | Bulk Longhorn and Prometheus I/O saturated the physical datastore shared with etcd | Resolved; recurrence mitigated |
| [INC-2026-004](./INC-2026-004-argocd-repo-server-oom-recovery.md) | 2026-07-25 | SEV-3 | Argo CD / GitOps | Cold-cache Helm reconciliation repeatedly OOM-killed the repository server | Resolved; prevention open |
| [INC-2026-005](./INC-2026-005-prometheus-tsdb-capacity-exhaustion.md) | 2026-07-25 | SEV-3 | Prometheus / Longhorn | A full 10 GiB TSDB volume crash-looped Prometheus during WAL replay | Resolved; Prometheus stopped pending #49 |
| [INC-2026-006](./INC-2026-006-buildkit-emptydir-filled-worker3-registry-readonly.md) | 2026-08-08 | SEV-3 | BuildKit / registry / Longhorn | An unbounded BuildKit `emptyDir` cache exhausted a worker's ephemeral storage, evicting BuildKit and leaving the registry volume remounted read-only | Resolved; prevention open |
| [INC-2026-007](./INC-2026-007-inotify-instance-pool-exhaustion.md) | 2026-08-12 | SEV-4 | All k3s nodes / kubelet | Stock `fs.inotify.max_user_instances=128` was shared per-node across kubelet and every pod, near exhaustion | Resolved |
| [INC-2026-008](./INC-2026-008-gpu-install-exhausted-worker3-ephemeral-storage.md) | 2026-09-06 | SEV-3 | `k3s-worker-3` / Immich / photos-relay / workbench / GPU Operator | The NVIDIA driver and GPU Operator images crossed the kubelet eviction threshold on a 40 GiB OS disk, evicting 18 unrelated pods because none declare `ephemeral-storage` requests | Resolved; prevention open |
| [INC-2026-009](./INC-2026-009-jobhunt-mysql-binlog-volume-exhaustion.md) | 2026-09-08 | SEV-3 | job-hunt / MySQL / Longhorn | Thirty days of MySQL binary logs filled an 8Gi volume, hanging every InnoDB commit until the connection pool exhausted and Django crash-looped; Prometheus fired correctly but Alertmanager discarded every alert | Resolved; alert delivery open (#92) |
| [INC-2026-010](./INC-2026-010-pve-dell-outage-single-replica-workbench-outage.md) | 2026-09-12 | SEV-3 | `pve-dell` / `k3s-worker-1` / Longhorn / workbench | A hypervisor outage faulted every single-replica volume on one worker and correctly-fired alerts were discarded, so it ran 47 hours; the replica-count remediation was then applied to a hot volume, shutting down its ext4 filesystem for a further 20 hours | Resolved; alert delivery (#92), RWO co-scheduling, and host root cause open |
| [INC-2026-011](./INC-2026-011-unattended-nvidia-upgrade-immich-outage.md) | 2026-09-25 | SEV-2 | `k3s-worker-3` / NVIDIA driver / Immich | `unattended-upgrades` replaced the NVIDIA driver under a loaded kernel module and stopped `nvidia-persistenced`, so no new GPU container could start; disk-pressure evictions then removed the running Immich pods and discarded alerts let the outage run ~11 days | Resolved; driver hold done; disk headroom, alert delivery (#92), and SSH open |
| [INC-2026-012](./INC-2026-012-pve-dell-usb-ssd-drops-off-bus.md) | 2026-11-02 | SEV-2 | `pve-dell` / USB SSD / `k3s-worker-1` / Longhorn | The USB SSD holding all of `pve-dell` dropped off the bus twice (11-02, 11-22). On 11-22 the loss of swap killed PID 1, and with `kernel.panic=0` the halted host stayed down until a physical power-cycle (14 and 8 days); pstore captured the mechanism | Mitigated (auto-reboot on panic/hung disk, PR #114); SSD trigger and alert delivery (#92) open |
| [INC-2026-013](./INC-2026-013-apparmor-stacking-gosu-hang-kernel-7.0.0-43.md) | 2026-11-30 | SEV-3 | `k3s-worker-1`/`-3` / AppArmor / databases | On kernel 7.0.0-43, `apparmor_restrict_unprivileged_unconfined=1` stacked container profiles with `unconfined`, denying in-process signals, so gosu/su-exec hung before `setuid` and every database crash-looped | Resolved (sysctl 0, PR #113); server-1 rollout and kernel-upgrade policy open |
