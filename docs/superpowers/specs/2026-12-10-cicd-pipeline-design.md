# CI/CD pipeline — neovara-homepage first, template for every project

**Date:** 2026-12-10
**Status:** Approved 2026-12-11. Prod hostname changed to `neovara-homepage.neovara.uk`; the Terraform-managed
tunnel (old section 6.7) was dropped, because the existing wildcard route already covers that name.
**Changed 2026-12-11, during phase 4 planning:** app repos no longer get write access to `neovara-deploy`;
they ask it to update itself (6.3, 6.4). Each app gets its own AppProject (6.5). The production image moved
to the official nginx image (6.1).
**Related:** `2026-10-18-devbox-vm-design.md` (Task 6 of that plan is paused while this is built); neovara-homepage README, "Deploying"

## 1. Intent

Build the delivery flow a typical Kubernetes company runs, from pull request to production, and
take `neovara-homepage` through it first. It is the simplest project (a static site, no backend,
no secrets), so every mistake here is cheap. The result must be reusable: adding the next project
should mean adding a folder and a workflow, not redesigning anything.

**Why:** the operator is applying for DevOps roles and is using this to practise the Kubernetes
and deployment-pipeline skills those roles ask for. So the flow has to match what is common in
industry, and the operator has to build it by hand. **The operator writes every Dockerfile,
workflow and manifest. The assistant supplies inputs, explains choices, reviews,
and verifies.**

**Success looks like:** a change to the homepage goes PR → checks → merge → staging automatically
→ one reviewed promotion → a gradual rollout on `https://neovara-homepage.neovara.uk`, with a rollback by
`git revert`. The operator can draw the whole thing from memory and explain why each box exists.

## 2. Goals, non-goals, anti-goals

**Goals**
- Pull requests are blocked until typecheck, tests, build, image build and an image scan pass.
- One image is built per merge and promoted unchanged. The same digest runs in staging and prod.
- The cluster changes only when git changes. CI has no cluster credentials.
- Staging and prod environments, with a reviewed promotion between them.
- A gradual prod rollout that stops and rolls back by itself when the new version fails.

**Non-goals (this project)**
- The read-only status API described in the homepage's `docs/api-spec.md`. The site ships with its
  mock snapshot data.
- Moving kiroku or job-hunt onto this flow. They keep the `deploy/`-in-app-repo pattern until each
  is brought over deliberately.
- Serving the site on `neovara.uk` itself, or managing Cloudflare in Terraform. The operator may do
  this separately later.
- Image signing plus an admission policy that enforces it, per-PR preview environments, and deploy
  notifications. These are good follow-ups (section 9), not part of this build.

**Anti-goals** (failure even if it technically works)
- A toy version that wouldn't survive an interview question: mutable `latest` tags, `kubectl apply`
  from CI, rebuilding the image per environment, long-lived personal tokens.
- Taking down any existing public app.
- The assistant writing the files "to save time".

## 3. What exists today (checked 2026-12-10)

- **neovara-homepage** (public repo, `main`, no branch protection): Vite + React + three.js.
  - Scripts: `dev`, `build` (`tsc --noEmit && vite build`), `preview`, `typecheck`. No tests, no lint.
  - `Dockerfile` has a single `dev` stage with no `COPY`. There is no `.dockerignore`.
  - `compose.yaml` (devbox dev loop) uses `build: .`.
  - All `VITE_*` settings are build-time. Today none need to differ per environment.
- **Existing app pattern (kiroku, job-hunt):** GitHub Actions push `sha-<short>` images to GHCR.
  Manifests live in the app repo's `deploy/`, and an Argo CD `Application` in homelab-k8s points at
  them. The `personal` AppProject allow-lists repos and namespaces. Tags are bumped by hand.
- **Argo CD** v3.4.4: `root` Application syncs `k8s/argocd/apps/` (not recursive); AppProjects come
  from `k8s/argocd/projects/`. Both auto-sync with prune and self-heal, so merging to homelab-k8s
  `main` *is* deploying.
- **Argo Rollouts** v1.9.0 is running, with the dashboard at `rollouts.in.neovara.uk`. Only the
  `whoami` demo uses it (blue-green).
- **Traefik** has the `TraefikService` CRD and is scraped by Prometheus
  (`traefik_service_requests_total` has live data). Prometheus Service:
  `kube-prometheus-stack-prometheus.monitoring:9090`.
- **Routing conventions:** public apps use the `web` entrypoint (TLS ends at Cloudflare);
  tailnet-only apps use `websecure` on `*.in.neovara.uk` with an empty `tls: {}` (the wildcard cert
  is the default).
- **Cloudflare tunnel:** `*.neovara.uk` → Traefik, with wildcard DNS and Cloudflare's certificate already
  covering it. Checked 2026-12-11: `https://neovara-homepage.neovara.uk` reaches Traefik and gets its 404.
  So a new public app needs only an `IngressRoute`.
- **Cluster:** three Ready nodes; workloads can run on `k3s-worker-1` and `k3s-worker-3`.

## 4. Approaches considered

The main choice was where deployment config lives and how new image tags reach it.

| Approach | What it trades off |
|---|---|
| **A. Manifests in the app repo** (kiroku today) | Simple and already works. But CI must commit tag bumps back into the repo that triggered it (loop risk, noisy history), environment config mixes with code, and it's uncommon past a few teams. |
| **B. Separate config repo, CI writes the bump** ✅ | The most common industry shape. App repo = build; config repo = what runs where. Staging is bumped automatically, prod by PR. Costs one more repo and a scoped bot credential. |
| **C. B, with Argo CD Image Updater writing tags** | No CI credential for the config repo, but one more controller to run and debug, and less universal. |

**The operator picked B, with a new repo rather than a folder in homelab-k8s.** homelab-k8s stays the
platform repo (cluster add-ons); the new repo holds app deployments. The CI bot never gets write
access to the repo that controls the cluster, and prod promotions get their own clean history.

## 5. The flow

```
 PR to neovara-homepage
   └─ ci: npm ci → typecheck → test → build → docker build → Trivy scan    (required to merge)

 merge to main
   └─ release: build image → push ghcr.io/harsh-upadhayay/neovara-homepage:sha-<short>@sha256:…
        └─ asks neovara-deploy to run bump.yml, which commits tag+digest
           to that app's overlays/staging                                  (no human step)
              └─ Argo CD syncs → staging: https://neovara-homepage.in.neovara.uk  (tailnet only)

 operator runs "promote" in neovara-deploy
   └─ bot opens a PR copying staging's tag+digest into overlays/prod
        └─ operator reads the diff and merges   ← the approval gate
              └─ Argo CD syncs → canary 25% → checks → 50% → checks → 100%
                    └─ https://neovara-homepage.neovara.uk

 rollback: git revert the promotion PR  (or abort a rollout in progress)
```

## 6. Components

### 6.1 Production image (neovara-homepage)
- Multi-stage Dockerfile: keep the `dev` stage, add a build stage (Node, `npm ci`, `npm run build`)
  and a final stage serving `dist/` from the official slim nginx image, run as uid 101 on port 8080.
  Base images are pinned by digest. (`nginx-unprivileged` was the first choice, but it had not been
  rebuilt since October and failed the Trivy gate with 33 fixable findings.)
- **`compose.yaml` must set `build.target: dev`.** Compose builds the *last* stage by default, so
  without this the dev loop would silently become the production image.
- **`.dockerignore` must exclude at least `node_modules`, `dist`, `.git`, `.devbox-migration`.**
  Otherwise `COPY` drags the host's `node_modules` into the build.
- nginx config: hashed files under `/assets` cached long-term as immutable; `index.html` always
  revalidated, so a new release shows up immediately; a plain health endpoint for probes.
- Works with a read-only root filesystem (writable `emptyDir` at `/var/cache/nginx` and `/run`).

### 6.2 CI on pull requests (neovara-homepage)
- Workflow on `pull_request`, with the steps in section 5. Trivy fails the build on fixable CRITICAL
  and HIGH vulnerabilities. Actions are pinned to full commit SHAs. Minimal `permissions:`.
- **Tests:** the repo has none, so add a small unit suite (Vitest fits Vite) starting with rules the
  README already promises, e.g. every component's angle falls inside its host's sector, and every
  traversal hop names a component that exists.
- `main` gets a ruleset: pull request required, CI check required, 0 approvals. On a solo account you
  can't approve your own PR; a team would set this to 1+ plus CODEOWNERS.

### 6.3 Release (neovara-homepage, on merge to `main`)
- Builds the final stage once, pushes `sha-<short>` to GHCR using the workflow's own `GITHUB_TOKEN`
  (`packages: write`), with buildx provenance and SBOM attestations. The digest is the job's output.
- The GHCR package must be **public** (new packages can start private), or the cluster needs a pull
  secret. Public matches the repo and is simpler.
- A second job asks `neovara-deploy` to run its `bump.yml`, passing the app name, tag and digest. It uses
  the trigger App (6.4), which can start workflows there but cannot write files.
- A green release therefore means "published and requested", not "deployed". The bump is its own run in
  `neovara-deploy`.

### 6.4 Config repo: `neovara-deploy` (new, public)
```
apps/neovara-homepage/
  base/                 Rollout, Service, ServiceAccount, NetworkPolicy
  overlays/staging/     namespace name, 1 replica, internal IngressRoute, image tag+digest
  overlays/prod/        namespace name, 2 replicas, PodDisruptionBudget, canary steps,
                        TraefikService, AnalysisTemplate, public IngressRoute, image tag+digest
.github/workflows/
  validate.yml          every overlay: kustomize build + kubeconform (with CRD schemas)
  bump.yml              started by an app's release; updates that app's staging overlay only
  promote.yml           manual trigger with an app name; opens the staging → prod PR
```
- **Kustomize, not Helm.** For your own apps with two environments, overlays are enough and keep the
  diffs readable. Helm stays for third-party charts, as homelab-k8s already does.
- Base uses an Argo `Rollout` with no canary steps (which behaves like a rolling update), and prod
  adds steps. Both environments then run the same kind of object.
- Pods run non-root with all capabilities dropped, `RuntimeDefault` seccomp and a read-only root
  filesystem. The overlays only *name* the namespace (Kustomize's `namespace:` field). They don't create
  it or set its limits: that is the platform's job (6.5).
- **App repos cannot write here.** GitHub permissions cover a whole repo, not a folder, so a write key in
  each app's CI would let any project change every other project, prod included. Two GitHub Apps, both
  installed only on `neovara-deploy`, split that power. Apps are used instead of personal tokens because
  their tokens are scoped and expire within an hour.

  | App | Permission | Key stored in |
  |---|---|---|
  | trigger | Actions: write | each app repo |
  | writer | Contents and Pull requests: write | `neovara-deploy` only, in an environment limited to `main` |

- **`bump.yml` does not trust its inputs.** The app must be an existing folder under `apps/`. The image
  path is built from the app's name, never passed in. The digest must exist in the registry and match the
  tag. It edits only that app's staging overlay, and refuses a commit older than the one deployed.
- Bumps are queued per app, not in one shared group: GitHub keeps only the newest waiting run in a group,
  so a shared one could drop another app's update. The push retries if `main` has moved.
- **What a compromised app repo can still do:** start workflows here, so at worst it points another app's
  staging at one of that app's own published images, or opens a promotion PR that the operator has to
  merge. It can't change manifests or prod.
- PRs opened by the writer App also run `validate`, which PRs opened with the default `GITHUB_TOKEN` would
  not.
- Ruleset on `main`: pull request and `validate` required, with the writer App as the only bypass, so
  staging bumps can land directly. With more than one team, add `CODEOWNERS` per app folder, or split the
  repo by team.

### 6.5 Argo CD wiring (homelab-k8s, via PR as usual)
- **The platform owns each app's namespaces** (decided 2026-12-30). Each `<app>-<env>` namespace, with its
  Pod Security `restricted` label, ResourceQuota and LimitRange, lives in homelab-k8s at
  `k8s/apps/<app>/`. A governance Application, `<app>-governance`, applies it, in the `default` project
  with sync-wave `0`. This is the pattern kiroku and job-hunt already use. Start quota and LimitRange from
  kiroku's values.
  - **Why not in the overlay:** anything in `neovara-deploy` can be edited by whoever edits the app's
    folder. A guardrail the app can loosen (`restricted` → `privileged`, a bigger quota) isn't a
    guardrail. Platform teams usually own the namespace, its quota and its security level, and app teams
    own what runs inside it.
  - **Why not Argo's `managedNamespaceMetadata`:** it can set the label on a namespace Argo creates, but
    not the quota or LimitRange, so they'd still need a home. One governance folder holds all three.
- **One AppProject per app**, named after it: source only `neovara-deploy`, and destinations only
  `<app>-staging` and `<app>-prod`. `clusterResourceWhitelist` is empty, so the app can't create any
  cluster-scoped object, not even a Namespace. `namespaceResourceBlacklist` blocks `ResourceQuota` and
  `LimitRange`, so the app can't override the platform's. This is what stops a manifest in one app's
  folder from deploying into another app's namespace, or from loosening its own limits.
- One **ApplicationSet** with a git directory generator over `apps/*/overlays/*`. It creates `<app>-<env>`
  Applications into a namespace of the same name, each in its app's project, with `CreateNamespace=false`
  and sync retries. The retries matter because sync waves don't order ApplicationSet-generated
  Applications against the governance one: on a new app's first sync, the namespace may not exist yet.
  A new project is a new folder in neovara-deploy, plus an AppProject and a governance folder here. A new project is a new folder
  in neovara-deploy plus one small AppProject here.
- Both environments auto-sync with prune and self-heal, like everything else here. For prod the gate
  is the promotion PR, not a manual sync.

### 6.6 Gradual rollout (prod)
- Canary: 25% → check → 50% → check → 100%, with traffic split by Traefik through a `TraefikService`.
- **Checks:** a Job that makes a batch of requests straight to the canary Service and fails on any
  non-200. A personal site gets too little traffic for a percentage-based metric alone to mean
  anything. Then a Prometheus query on Traefik's 5xx ratio for the canary, written so that "no
  traffic" counts as a pass, not an error.
- A failed check aborts the rollout and returns all traffic to the stable version.
- **An abort protects users but does not change git.** `overlays/prod` still names the bad version, so
  Argo CD shows the app as Degraded until the promotion PR is reverted. The runbook must say so.
- A version that never becomes ready must abort too, not sit at 25% forever (set a progress deadline
  that aborts).

## 7. Build order

Each phase ends with something working and a check that proves it.

| # | Phase | Done when |
|---|---|---|
| 1 | Production image | `docker run --read-only` (plus tmpfs) as non-root serves the site on the devbox, and `docker compose up` still starts Vite. |
| 2 | PR checks | A PR with a deliberate type error can't be merged; a clean one can. |
| 3 | Release to GHCR | A merge publishes `sha-<short>`, and the digest can be pulled without logging in. |
| 4 | neovara-deploy, Argo wiring, staging | A merged homepage change appears on `neovara-homepage.in.neovara.uk` with no manual step. |
| 5 | Prod and promotion | Promoting by PR puts the same digest on `https://neovara-homepage.neovara.uk`. |
| 6 | Gradual rollout | A deliberately broken image is stopped at 25% and rolled back on its own while the site stays up. |

Phase 5 ships prod as a plain rollout first, so phase 6 changes one thing at a time.

## 8. Left to the builder

Test choice and count; exact nginx settings and headers; workflow structure and caching; canary pause
lengths and check thresholds; the `validate` tooling; how `promote.yml` finds the last promoted commit
for its PR description.

## 9. Follow-ups, in rough interview value

1. Sign images with cosign (keyless, GitHub OIDC), and have a cluster policy (Kyverno) reject
   unsigned ones.
2. Argo CD notifications: deploy markers on Grafana, failure alerts to Discord.
3. Per-PR preview environments (an ApplicationSet pull-request generator).
4. Bring kiroku onto this flow: the first app with a backend, secrets (External Secrets) and a
   database migration step.
