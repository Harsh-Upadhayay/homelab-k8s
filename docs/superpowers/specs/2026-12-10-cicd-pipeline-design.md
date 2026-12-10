# CI/CD pipeline — neovara-homepage first, template for every project

**Date:** 2026-12-10
**Status:** Design — awaiting approval
**Related:** `2026-10-18-devbox-vm-design.md` (Task 6 of that plan is paused while this is built); neovara-homepage README, "Deploying"

## 1. Intent

Build the delivery flow a typical Kubernetes company runs, from pull request to production, and
take `neovara-homepage` through it first. It is the simplest project (a static site, no backend,
no secrets), so every mistake here is cheap. The result must be reusable: adding the next project
should mean adding a folder and a workflow, not redesigning anything.

**Why:** the operator is applying for DevOps roles and is using this to practise the Kubernetes
and deployment-pipeline skills those roles ask for. So the flow has to match what is common in
industry, and the operator has to build it by hand. **The operator writes every Dockerfile,
workflow, manifest and Terraform file. The assistant supplies inputs, explains choices, reviews,
and verifies.**

**Success looks like:** a change to the homepage goes PR → checks → merge → staging automatically
→ one reviewed promotion → a gradual rollout on `https://neovara.uk`, with a rollback by
`git revert`. The operator can draw the whole thing from memory and explain why each box exists.

## 2. Goals, non-goals, anti-goals

**Goals**
- Pull requests are blocked until typecheck, tests, build, image build and an image scan pass.
- One image is built per merge and promoted unchanged. The same digest runs in staging and prod.
- The cluster changes only when git changes. CI has no cluster credentials.
- Staging and prod environments, with a reviewed promotion between them.
- A gradual prod rollout that stops and rolls back by itself when the new version fails.
- The public hostname is managed in Terraform instead of by hand in the Cloudflare dashboard.

**Non-goals (this project)**
- The read-only status API described in the homepage's `docs/api-spec.md`. The site ships with its
  mock snapshot data.
- Moving kiroku or job-hunt onto this flow. They keep the `deploy/`-in-app-repo pattern until each
  is brought over deliberately.
- Image signing plus an admission policy that enforces it, per-PR preview environments, and deploy
  notifications. These are good follow-ups (section 9), not part of this build.

**Anti-goals** (failure even if it technically works)
- A toy version that wouldn't survive an interview question: mutable `latest` tags, `kubectl apply`
  from CI, rebuilding the image per environment, long-lived personal tokens.
- Taking down any existing public app. The tunnel change in phase 5 is the one step that could.
- The assistant writing the files "to save time".

## 3. What exists today (checked 2026-12-10)

- **neovara-homepage** (public repo, `main`, no branch protection): Vite + React + three.js.
  - Scripts: `dev`, `build` (`tsc --noEmit && vite build`), `preview`, `typecheck`. No tests, no lint.
  - `Dockerfile` has a single `dev` stage with no `COPY`. `.dockerignore` is empty.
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
- **Cloudflare tunnel:** remotely managed, so its routes live in Cloudflare, not in git. The live
  config has exactly two rules: `*.neovara.uk` → `http://traefik.traefik.svc.cluster.local:80`, then
  a catch-all 404. **`neovara.uk` itself has no DNS record**; `www.neovara.uk` already resolves to
  Cloudflare.
- **Terraform:** one stack per directory under `terraform/`, with state in S3
  (`neovara-terraform-state`, key `<stack>/terraform.tfstate`, `use_lockfile`). There is no
  Cloudflare provider yet. Secrets convention: `terraform/aws/SECRETS.md` and SSM.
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
        └─ bot commits tag+digest to neovara-deploy: overlays/staging      (no human step)
              └─ Argo CD syncs → staging: https://neovara-homepage.in.neovara.uk  (tailnet only)

 operator runs "promote" in neovara-deploy
   └─ bot opens a PR copying staging's tag+digest into overlays/prod
        └─ operator reads the diff and merges   ← the approval gate
              └─ Argo CD syncs → canary 25% → checks → 50% → checks → 100%
                    └─ https://neovara.uk

 rollback: git revert the promotion PR  (or abort a rollout in progress)
```

## 6. Components

### 6.1 Production image (neovara-homepage)
- Multi-stage Dockerfile: keep the `dev` stage, add a build stage (Node, `npm ci`, `npm run build`)
  and a final stage serving `dist/` from unprivileged nginx (non-root, port 8080). Base images are
  pinned by digest.
- **`compose.yaml` must set `build.target: dev`.** Compose builds the *last* stage by default, so
  without this the dev loop would silently become the production image.
- **`.dockerignore` must exclude at least `node_modules`, `dist`, `.git`, `.devbox-migration`.**
  Otherwise `COPY` drags the host's `node_modules` into the build.
- nginx config: hashed files under `/assets` cached long-term as immutable; `index.html` always
  revalidated, so a new release shows up immediately; a plain health endpoint for probes.
- Works with a read-only root filesystem (writable `emptyDir` for nginx's temp paths).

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
- A second job gets a short-lived token from the GitHub App (6.4), sets the tag and digest in
  `neovara-deploy` `apps/neovara-homepage/overlays/staging`, and commits to `main`. A `concurrency`
  group stops two releases racing.

### 6.4 Config repo: `neovara-deploy` (new, public)
```
apps/neovara-homepage/
  base/                 Rollout, Service, ServiceAccount, NetworkPolicy
  overlays/staging/     namespace, quota, LimitRange, 1 replica, internal IngressRoute, image tag+digest
  overlays/prod/        namespace, quota, LimitRange, 2 replicas, PodDisruptionBudget, canary steps,
                        TraefikService, AnalysisTemplate, public IngressRoute, image tag+digest
.github/workflows/
  validate.yml          every overlay: kustomize build + kubeconform (with CRD schemas)
  promote.yml           manual trigger with an app name; opens the staging → prod PR
```
- **Kustomize, not Helm.** For your own apps with two environments, overlays are enough and keep the
  diffs readable. Helm stays for third-party charts, as homelab-k8s already does.
- Base uses an Argo `Rollout` with no canary steps (which behaves like a rolling update), and prod
  adds steps. Both environments then run the same kind of object.
- Namespaces carry the Pod Security `restricted` label; pods run non-root with all capabilities
  dropped, `RuntimeDefault` seccomp and a read-only root filesystem. Start quota and LimitRange from
  kiroku's values.
- **GitHub App** (created by the operator, installed only on `neovara-deploy`, with Contents and Pull
  requests write). Its ID and private key are stored as Actions secrets in both repos. Used instead
  of a personal token because its tokens are scoped and expire within an hour. PRs it opens also run
  `validate`, which PRs opened with the default `GITHUB_TOKEN` would not.
- Ruleset on `main`: pull request and `validate` required, with the App as the only bypass, so
  staging bumps can land directly. Known limit: the bypass technically lets the App write to prod
  too. What prevents that is the workflow code, which is itself reviewed.

### 6.5 Argo CD wiring (homelab-k8s, via PR as usual)
- A new AppProject `apps`: source only `neovara-deploy`, destinations only `*-staging` and `*-prod`
  namespaces, and cluster-scoped access limited to `Namespace`.
- One **ApplicationSet** with a git directory generator over `apps/*/overlays/*`. It creates
  `<app>-<env>` Applications into a namespace of the same name. A new project becomes a new folder in
  neovara-deploy, with nothing to change in homelab-k8s.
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

### 6.7 Public hostname (homelab-k8s, `terraform/cloudflare/`)
- A new stack following the repo's conventions, with state key `cloudflare/terraform.tfstate` and an
  API token limited to this zone's DNS and this tunnel.
- Manages the tunnel's routes and a proxied apex record for `neovara.uk`.
- **Risk: Terraform replaces the tunnel's whole route list.** The config must keep `*.neovara.uk` →
  Traefik and the 404 catch-all, and only add `neovara.uk`. Check the plan against the live rules
  before applying, then check that the existing public apps still respond.
- `www.neovara.uk` redirects to `neovara.uk` (it already reaches Cloudflare and would otherwise 404
  in Traefik).

## 7. Build order

Each phase ends with something working and a check that proves it.

| # | Phase | Done when |
|---|---|---|
| 1 | Production image | `docker run --read-only` (plus tmpfs) as non-root serves the site on the devbox, and `docker compose up` still starts Vite. |
| 2 | PR checks | A PR with a deliberate type error can't be merged; a clean one can. |
| 3 | Release to GHCR | A merge publishes `sha-<short>`, and the digest can be pulled without logging in. |
| 4 | neovara-deploy, Argo wiring, staging | A merged homepage change appears on `neovara-homepage.in.neovara.uk` with no manual step. |
| 5 | Prod, promotion, public hostname | Promoting by PR puts the same digest on `https://neovara.uk`, and existing public apps still work. |
| 6 | Gradual rollout | A deliberately broken image is stopped at 25% and rolled back on its own while the site stays up. |

Phase 5 ships prod as a plain rollout first, so phase 6 changes one thing at a time.

## 8. Left to the builder

Test choice and count; exact nginx settings and headers; workflow structure and caching; canary pause
lengths and check thresholds; the `validate` tooling; how `promote.yml` finds the last promoted commit
for its PR description; whether the existing wildcard DNS record is also imported into Terraform.

## 9. Follow-ups, in rough interview value

1. Sign images with cosign (keyless, GitHub OIDC), and have a cluster policy (Kyverno) reject
   unsigned ones.
2. Argo CD notifications: deploy markers on Grafana, failure alerts to Discord.
3. Per-PR preview environments (an ApplicationSet pull-request generator).
4. Bring kiroku onto this flow: the first app with a backend, secrets (External Secrets) and a
   database migration step.
