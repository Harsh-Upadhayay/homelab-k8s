# INC-2026-013: On kernel 7.0.0-43, AppArmor stacking stopped gosu/su-exec from dropping root, so every database crash-looped

## Incident metadata

| Field | Value |
| --- | --- |
| Date | 2026-11-30 |
| Severity | SEV-3 |
| Status | Resolved; server-1 rollout and an upstream report open |
| Systems | `k3s-worker-1` and `k3s-worker-3` (Ubuntu 26.04, kernel 7.0.0-43-generic), containerd/runc in k3s v1.36.2+k3s1, AppArmor profile `cri-containerd.apparmor.d`; immich-postgres, job-hunt mysql, nextcloud-db, `workbench/pwm-mysql` |
| Start | 2026-11-29 22:34 JST (`k3s-worker-1` first boot on 7.0.0-43, right after the INC-2026-012 power-cycle). `pwm-mysql` on `k3s-worker-3` was already stuck from 2026-11-22 21:21 JST |
| End | 2026-11-30 ~13:20 JST (all three databases rolled out; all 24 Argo apps Synced/Healthy) |
| Duration | ≈ 14 h 45 min, extending an outage that had already run since 11-22 under INC-2026-012. `pwm-mysql` is still stuck at the time of writing (left untouched at the user's request) |
| Detection | Responder bringing the cluster up after INC-2026-012 saw immich-server, django, celery-beat and nextcloud-cron failing to reach their databases, then 200+ liveness-probe restarts on each database |
| Data impact | No loss, verified. The databases never got as far as starting their server process, so their data directories were not touched. After the fix all three started normally on their existing volumes, and the dependent apps (Immich API ping 200, Nextcloud login 302, job-hunt) worked |

## Executive summary

After `pve-dell` was power-cycled (INC-2026-012), `k3s-worker-1` booted kernel 7.0.0-43 for the first
time; `unattended-upgrades` had installed it. On that kernel, with Ubuntu 26.04's default
`kernel.apparmor_restrict_unprivileged_unconfined=1`, every container process received a stacked
AppArmor label, `cri-containerd.apparmor.d//&unconfined`. The containerd profile allows signals only to
peer `cri-containerd.apparmor.d`, so a process could no longer signal its own threads. Official database
images drop root with `gosu` (Go) or `su-exec` (musl C), and both signal every thread before calling
`setuid`. Both now spun at 100% CPU forever, and the liveness probe killed and restarted them. Setting the
sysctl to 0 on the workers fixed it immediately, with no reboot. It is now managed by Ansible (PR #113).

## Impact

- immich-postgres, job-hunt mysql and nextcloud-db (all on `k3s-worker-1`) never became ready: 205,
  246 and 205 restarts in ~14 h. Immich, Nextcloud and job-hunt (django, celery-beat) were down for that
  window, on top of INC-2026-012.
- `workbench/pwm-mysql` on `k3s-worker-3` has been stuck at `Switching to dedicated user 'mysql'` since
  `k3s-worker-3`'s 2026-11-22 reboot. The same mechanism, unnoticed for 8 days.
- Responder-induced: a diagnostic pod pulled `mysql:8.0` (~800 MB) onto `k3s-worker-3`, whose 38 GB root
  disk then crossed the kubelet eviction threshold. `job-hunt/django` (already crash-looping) and
  `workbench/buildkit` were evicted. Both were recreated by their Deployments. Fixed with
  `crictl rmi --prune` (85% → 75%).
- Not affected: anything that doesn't change user at startup (Redis, the web apps themselves, Longhorn,
  Argo CD), and the control plane (`k3s-server-1` is still on 7.0.0-38).

## Detection

There was no alert (#92). The useful signals, in the order they were found:

1. Application logs: `Can't connect to server on 'mysql'`, `connection refused` to postgres.
2. Database pods `0/1 Running` with hundreds of restarts and **empty logs**. postgres:16-alpine
   logged nothing at all, and mysql logged only its entrypoint banner. A database that can't read its
   disk usually complains; silence pointed earlier, at the entrypoint.
3. `ps` on the node: `gosu postgres docker-entrypoint.sh …` in state `R` at 99.9% CPU; `strace` showed
   the main thread in a `sched_yield` loop while the other threads waited on futexes.
4. The decisive one, the node's kernel log:
   `apparmor="DENIED" operation="signal" profile="cri-containerd.apparmor.d" comm="gosu" requested_mask="send" signal=rtmin+1 peer="cri-containerd.apparmor.d//&unconfined"`.

A kernel-log alert on `apparmor="DENIED"` from Loki would have pointed straight at it.

## Timeline

All times JST.

| Time | Event |
| --- | --- |
| before 11-16 | `k3s-worker-3` already runs 7.0.0-43 (node list, 11-16). `k3s-worker-1` runs 7.0.0-38; its databases start normally on 11-16 |
| 11-16 → 11-22 (inferred) | `unattended-upgrades` installs `linux-image-7.0.0-43-generic` on `k3s-worker-1` (apt history: `automatic`). Inferred window: GRUB boots the newest kernel, and the 11-16 18:50 boot still came up on 7.0.0-38. It isn't used until the next boot |
| 11-22 21:20 | `k3s-worker-3` reboots (outage-2 resize to 16 GiB). `pwm-mysql` starts at 21:21 and hangs at `Switching to dedicated user 'mysql'` |
| 11-29 22:34 | `k3s-worker-1` boots 7.0.0-43 for the first time (Dell power-cycled, INC-2026-012). Its databases start crash-looping |
| 11-30 12:58 | Responder finds Dell, quorum, nodes and Longhorn healthy; apps failing on database connections |
| 11-30 ~13:00 | Database pods: 200+ restarts, liveness-probe kills, empty logs. No I/O pressure, no D-state tasks |
| 11-30 ~13:02 | `gosu` found spinning in `sched_yield`; kernel versions compared (worker-1 38 → 43) |
| 11-30 ~13:04 | Throwaway pods: plain `id` completes; `gosu mysql id` and `su-exec postgres id` hang on worker-1. Test pods on worker-3 are evicted (responder-caused disk pressure, see Impact) |
| 11-30 ~13:06 | On the node itself (outside containers) `setpriv --reuid` works in 0.02 s. Kernel log shows the AppArmor signal denials (105 since boot on worker-1) |
| 11-30 ~13:07 | AppArmor userspace differs (worker-1 5.0.0~beta1, worker-3 5.0.2), but worker-3 shows the identical denial, so the userspace version is ruled out |
| 11-30 ~13:08 | `change_onexec … unprivileged unconfined converted to stacking` found in the kernel log; `kernel.apparmor_restrict_unprivileged_unconfined=1` on all nodes |
| 11-30 ~13:10 | Automation is blocked from changing the security sysctl; the user approves and runs it on both workers (persisted in `/etc/sysctl.d/60-k3s-apparmor-unconfined.conf`) |
| 11-30 ~13:11 | `gosu mysql id` (worker-1) and `su-exec postgres id` (worker-3) complete instantly |
| 11-30 ~13:13 | Databases restarted, then immich-server, django, celery-*, nextcloud; all roll out |
| 11-30 ~13:20 | Next Nextcloud cron run completes; 24 Argo apps Synced/Healthy; no new signal denials |
| 11-30 ~13:25 | PR #113 merged: the setting is managed in `ansible/roles/k3s_node` |

## Technical root cause

### Vocabulary

Analogy: a building (the node) where every container is a locked office, and AppArmor is the building's
badge system.

- **AppArmor profile.** A badge listing what its holder may do: open these files, send signals to
  holders of these badges. Containers get the `cri-containerd.apparmor.d` badge.
- **`change_onexec`.** "Swap to this badge when I next walk through a door (exec)". runc uses it to put
  the container's first process on the containerd badge.
- **Unconfined.** No badge restrictions at all; normal host processes, including runc itself.
- **Stacking (`A//&B`).** Wearing two badges at once. An action is allowed only if **both** badges allow
  it. As a *peer*, you are matched by your full stacked identity, not one badge.
- **`kernel.apparmor_restrict_unprivileged_unconfined`.** Ubuntu hardening: if an *unprivileged*,
  unconfined process asks to change badge, the kernel doesn't swap the badge; it **stacks** the new one on
  top of `unconfined`, so the process can't shed restrictions it doesn't own.
- **Signals between threads.** A signal is a tap on the shoulder. AppArmor checks both who taps and who
  is tapped.
- **gosu / su-exec and `setuid`.** Small programs in database images that switch from root to the
  database user, then exec the server. Linux tracks user identity *per thread*, so a multi-threaded process
  (Go always is, and musl takes the same route) must tap every thread and wait until each one has switched.
  Only then is it safe to continue.

### Causal chain

1. runc finishes setting up the container. It has already dropped its capabilities, so to the kernel it is an
   *unprivileged unconfined* process, and then it calls `change_onexec("cri-containerd.apparmor.d")`.
2. On 7.0.0-43, with the restriction sysctl at 1, the kernel converts that into a stack. The container's
   processes run as `cri-containerd.apparmor.d//&unconfined` (logged: `change_profile unprivileged
   unconfined converted to stacking`).
3. The containerd profile's signal rule names peer `cri-containerd.apparmor.d`, and the stacked label
   doesn't match it. Every signal from a container process to its own threads is denied.
4. gosu sends `rtmin+1` to each thread before `setuid` (Go's all-threads syscall; musl's `__synccall`
   behaves the same). The taps are refused, so the waiting loop (`sched_yield`) never ends. `timeout` can't
   stop it either, because its SIGTERM is denied the same way.
5. The database server is never exec'd, logs stay empty, `pg_isready`/`mysqladmin` time out, the liveness
   probe kills the container, and the cycle repeats.

Confirmed facts: the denial messages, the stacked label, the fix (sysctl 0 → instant success on both
workers), and worker-1's 38 → 43 kernel change coinciding with onset. Not established: what exactly
changed between 7.0.0-38 and 7.0.0-43 (the same sysctl value was in force on both).

## Contributing factors

- **Unattended kernel upgrades take effect at an unplanned reboot.** Here the reboot was the
  INC-2026-012 power-cycle, so two unrelated faults landed together and the second looked like part of
  the first.
- **Nodes drift.** `k3s-worker-3` got AppArmor 5.0.2 from a manual `dist-upgrade` on 08-20;
  `k3s-worker-1` still had a 5.0.0 beta, because `unattended-upgrades` only installs from the security pocket.
  That was a red herring here, but drift slows diagnosis.
- **`pwm-mysql` was broken for 8 days unnoticed.** No alert delivery (#92), and it's an on-demand dev
  workload nobody was watching.
- **The liveness probe hides the symptom.** Each restart wipes the evidence (CPU spin, process
  state) unless you catch the ~90 s window.

## Resolution and recovery

- The user ran, on `k3s-worker-1` and `k3s-worker-3`:
  `echo "kernel.apparmor_restrict_unprivileged_unconfined = 0" | sudo tee /etc/sysctl.d/60-k3s-apparmor-unconfined.conf && sudo sysctl -p …`
- Verified with throwaway pods: `gosu mysql id` → `uid=999(mysql)`; `su-exec postgres id` → `uid=70(postgres)`.
- `kubectl rollout restart` of the three databases, then their dependants; stale `Unknown`/`Evicted`
  pod objects deleted; waited for a successful `nextcloud-cron` run (the app showed Degraded until then).
- PR #113 adds the same file and value to `ansible/roles/k3s_node`. `apparmor_restrict_unprivileged_userns`
  stays at 1.

## What went well

- Working bottom-up from "empty logs + 100% CPU" to `strace` to the kernel log found the cause in about 10 minutes.
- Two different tools (Go gosu, musl su-exec) hanging identically, while host-side `setpriv` worked, cleanly
  separated "kernel/LSM in containers" from "gosu bug".
- The automation guard stopped an unreviewed change to a security control; the human approved it explicitly.

## What did not go well

- A diagnostic image pull pushed `k3s-worker-3` into DiskPressure and evicted two pods. On a node
  already known to be tight (INC-2026-006, INC-2026-008), test pods should use images already present.
- The first test-pod cleanup deleted the pods before their output was read, costing a rerun.
- The upgrade of the AppArmor userspace was nearly chosen as the fix; checking worker-3's log first avoided
  a change that wouldn't have helped.

## Where we got lucky

- The sysctl is live-toggleable. A fix needing a reboot of the Dell would have been very unwelcome
  right after INC-2026-012.
- `k3s-server-1` is still on 7.0.0-38. On 43 the same issue could affect any control-plane component
  image that drops root this way.

## Corrective and preventive actions

| Priority | Action | Owner | Status | Completion evidence |
| --- | --- | --- | --- | --- |
| P0 | Set `kernel.apparmor_restrict_unprivileged_unconfined=0` on the workers, managed in git | Harsh | Done | PR #113; `sysctl` on both workers → 0; test pods succeed |
| P1 | Run the `k3s_node` role on `k3s-server-1` before it boots 7.0.0-43 | Harsh | Open | `sysctl kernel.apparmor_restrict_unprivileged_unconfined` → 0 on `k3s-server-1` |
| P1 | Restart `workbench/pwm-mysql` (stuck since 11-22), when the user is ready | Harsh | Open | Pod `1/1 Running` |
| P1 | Route alerts to a human (#92); add a Loki alert on `apparmor="DENIED"` from k3s nodes | Harsh | Open | Test alert delivered; rule fires on a deliberate denial |
| P2 | Decide how kernel upgrades reach nodes: hold the kernel for unattended upgrades and roll new kernels deliberately, one node at a time | Harsh | Open | Documented policy, plus an apt pin or hold managed by Ansible |
| P2 | Report upstream (Ubuntu kernel / containerd) that runc's `change_onexec` gets stacked on 7.0.0-43, breaking in-container signals | Harsh | Open | Bug link |
| P2 | Bring `k3s-worker-1`'s AppArmor userspace to the same version as the other nodes (drift, not the cause) | Harsh | Open | `dpkg-query -W apparmor` identical on all nodes |

## Lessons and review questions

- **Empty logs plus 100% CPU is a startup-time hang, not a database problem.** Look at the process before
  the data.
- **Compare against the host.** If a syscall works on the node and fails in a container, the difference
  is the container's confinement (LSM, seccomp, namespaces).
- **Kernel logs carry LSM decisions.** `dmesg | grep DENIED` should be an early step whenever containers
  misbehave without explanation.
- Review questions:
  - Why does `setuid` in a multi-threaded process need to signal every thread at all?
  - What is the difference between `apparmor_restrict_unprivileged_unconfined` and
    `apparmor_restrict_unprivileged_userns`, and which threat does each block?
  - Why is runc "unprivileged" at the moment it changes profile, even though it runs as root?
  - Which other images in the cluster drop privileges with gosu/su-exec, and would they have failed too?

## Evidence

- Kernel log on `k3s-worker-1`: `apparmor="DENIED" operation="signal" … comm="gosu" signal=rtmin+1 peer="cri-containerd.apparmor.d//&unconfined"`
  (105 since boot before the fix, 0 after).
- Kernel log: `apparmor="AUDIT" operation="change_onexec" info="change_profile unprivileged unconfined converted to stacking" comm="runc:[2:INIT]" target="cri-containerd.apparmor.d//&unconfined"`.
- `strace -f -p <gosu pid>`: main thread looping on `sched_yield`, other threads in `futex(FUTEX_WAIT_PRIVATE)`.
- Kernels: `k3s-server-1` 7.0.0-38, `k3s-worker-1`/`k3s-worker-3` 7.0.0-43.
- PR #113.
- Related: [INC-2026-012](./INC-2026-012-pve-dell-usb-ssd-drops-off-bus.md), INC-2026-006 and INC-2026-008 (`k3s-worker-3` disk headroom).
