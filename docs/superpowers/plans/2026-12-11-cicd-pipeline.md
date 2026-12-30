# CI/CD Pipeline Implementation Plan

> **For agentic workers:** this plan is **operator-executed, not agent-executed**. The operator writes
> every file to learn. For each step: explain the idea, give the inputs, let the operator write it,
> review what they wrote, then run the check together. Do not write the file for them or dispatch
> subagents to implement it. Skip Docker and basic Kubernetes vocabulary; define anything newer.

**Goal:** take neovara-homepage from pull request to a gradual production rollout, as the template for
every later project.

**Architecture:** the app repo tests the code and builds one image. It then asks
a separate config repo (`neovara-deploy`) to record that image's digest, and Argo CD applies it. Prod gets the same digest through a
promotion PR.

**Tech stack:** GitHub Actions, GHCR, Trivy, Kustomize, Argo CD (ApplicationSet), Argo Rollouts, Traefik.

**Spec:** `docs/superpowers/specs/2026-12-10-cicd-pipeline-design.md`

## Global constraints

- Staging is `neovara-homepage.in.neovara.uk` (tailnet). Prod is `neovara-homepage.neovara.uk` (public).
- Image: `ghcr.io/harsh-upadhayay/neovara-homepage:sha-<7 chars>`, always deployed by digest.
- Base images are pinned by digest, and GitHub Actions by full commit SHA.
- Containers run non-root with a read-only root filesystem and all capabilities dropped.
- App repos never get write access to neovara-deploy. They can only start its workflows.
- CI never gets cluster credentials. No `latest` tags. No image rebuild per environment.
- Changes to homelab-k8s go through a PR the operator reads and merges.

## Review focus

| Easy to miss | Expected | Checked in |
|---|---|---|
| A browser cached the old `index.html` after a release | The new release shows on a normal reload | 1 |
| `docker compose up` after the prod stage exists | Still starts Vite | 1 |
| Two merges land close together | Staging ends on the newer one | 4 |
| Promoting when prod already matches staging | The workflow says so and opens no PR | 5 |
| The canary gets no visitors | The rollout still completes | 6 |

---

### Phase 1: Production image

**Repo:** neovara-homepage, branch `feat/production-image`
**Files:** modify `vite.config.ts`, `Dockerfile`, `compose.yaml`; create `.dockerignore`, `nginx.conf`
**Produces:** a final stage named `prod`, listening on 8080, with `GET /healthz` returning 200.
**Learn:** multi-stage builds, layer caching, build context, immutable assets, read-only containers.

- [x] **1. Make the build pass.** `npm run build` fails on `main` today: `vite.config.ts` uses `process`,
      but Node's types aren't installed (since f8aaea0). Nothing sets `VITE_ALLOWED_HOSTS` any more, so
      remove the `allowedHosts` setting and its comment.
      Check: `docker compose exec web npm run build` succeeds.
- [x] **2. `.dockerignore`:** `node_modules`, `dist`, `.git`, `.devbox-migration`.
- [x] **3. `nginx.conf`:** listen on 8080; `/assets/` cached for a year as `immutable`; everything else
      `no-cache`; `/healthz` returns 200; unknown paths return 404 (the app uses hash routes, so no
      fallback to `index.html`).
- [x] **4. `Dockerfile`:** keep `dev`; add `build` (dependencies installed before the source is copied)
      and `prod` (only `dist/` and `nginx.conf` on top of nginx).
      Bases: `node:22@sha256:a9d1a8d55c021ed343f07bf360b214da01a663c00e1ea1ab925e64b296611a31`,
      `nginx:1.30.9-alpine3.24-slim@sha256:42e4bf30f03dc544d9e7d5e3c09bb8eb7dea1e72f6892c9f828474c8d8e2ec84`
      (changed in phase 2, after the first base failed the scan; needs `apk upgrade` and `USER 101`)
- [x] **5. `compose.yaml`:** build the `dev` target.
- [x] **6. Check it locked down:**
      `docker run --rm --read-only --tmpfs /var/cache/nginx:mode=1777 --tmpfs /run:mode=1777 --cap-drop ALL -p 127.0.0.1:4101:8080 <image>`
      → `/` 200, `/healthz` 200, `/nope` 404, runs as uid 101, page loads through an ssh tunnel.
      `docker compose up -d --build` still serves Vite on 4100.
- [x] **7. Commit, push, open a PR, merge.**

### Phase 2: Checks on every pull request

**Repo:** neovara-homepage, branch `ci/pull-request-checks`
**Files:** create `.github/workflows/ci.yml` and tests under `src/data/`; modify `package.json` (Vitest, `test` script)
**Produces:** a required check named `ci`.
**Learn:** workflow, job and step; runner; `permissions`; pinning actions; rulesets.

- [x] **1. Tests first:** every component's angle is inside its host's sector; every traversal hop names a
      component that exists. Break one on purpose to see it fail.
- [x] **2. Workflow on `pull_request`:** `npm ci`, typecheck, test, build, then build the `prod` image
      without pushing it.
- [x] **3. Trivy:** scan that image; fail on fixable HIGH and CRITICAL findings.
- [x] **4. Ruleset on `main`:** PR required, `ci` required, 0 approvals.
- [x] **5. Check:** a PR with a type error can't be merged; a clean PR can.

### Phase 3: Publish the image

**Repo:** neovara-homepage
**Files:** create `.github/workflows/release.yml`
**Produces:** a job output `digest` and a tag `sha-<7 chars>`.
**Learn:** tags vs digests, registry auth with `GITHUB_TOKEN`, SBOM and provenance.

- [x] **1. Workflow on push to `main`:** build `prod` once, push to GHCR, attach SBOM and provenance,
      expose the digest.
- [x] **2. Make the GHCR package public** after the first push.
- [x] **3. Check:** after `docker logout ghcr.io`, the devbox can pull the image by digest and run it.

### Phase 4: Config repo and automatic staging

**Repos:** neovara-deploy (new), homelab-k8s (PR), neovara-homepage
**Files:** `apps/neovara-homepage/{base,overlays/staging}/`, `.github/workflows/{validate,bump}.yml`; in homelab-k8s
`k8s/argocd/projects/neovara-homepage.yaml`, `k8s/argocd/apps/app-deployments.yaml`,
`k8s/apps/neovara-homepage/` (namespace, quota, LimitRange) and `k8s/argocd/apps/neovara-homepage-governance.yaml`;
extend `release.yml`
**Consumes:** the digest and tag from phase 3.
**Produces:** namespace and Argo Application `neovara-homepage-staging`.
**Learn:** GitOps, Kustomize base and overlays, AppProject, ApplicationSet, GitHub Apps.

- [ ] **1. Base and staging overlay,** with the image set by hand to the phase 3 digest. `kustomize build`
      renders cleanly. The overlay names the namespace but doesn't create it (spec 6.5).
      - [x] Base: Rollout, Service, ServiceAccount (neovara-deploy `e517e3f`).
      - [ ] Staging overlay: `namespace:`, `images:`, replicas patch, internal IngressRoute.
- [ ] **2. `validate.yml`:** render every overlay and check it with kubeconform.
- [ ] **3. Governance, AppProject and ApplicationSet** in homelab-k8s, by PR: the staging namespace (PSA
      `restricted` label, quota, LimitRange) and its governance Application, then the AppProject (no
      cluster-scoped kinds; ResourceQuota and LimitRange blocked) and the ApplicationSet.
      Check: staging is Synced and Healthy, and the site loads on the tailnet only. A pod running as root
      is refused in that namespace.
- [ ] **4. Two GitHub Apps,** both installed only on neovara-deploy: trigger (Actions write, key in the app
      repo) and writer (Contents and Pull requests write, key in a neovara-deploy environment limited to
      `main`). Ruleset on `main` with the writer as the only bypass.
- [ ] **5. `bump.yml` in neovara-deploy:** takes app, tag and digest, checks them (spec 6.4), and commits to
      that app's staging overlay. One `concurrency` group per app; never replaces a newer release with an
      older one. Then a `deploy-staging` job in `release.yml` starts it.
- [ ] **6. Check:** merge a visible change and watch it reach staging untouched. Then merge two quickly.
      Ask for an app that doesn't exist, and for a digest that isn't that app's: both are refused.

### Phase 5: Prod and promotion

**Repo:** neovara-deploy
**Files:** `apps/neovara-homepage/overlays/prod/`, `.github/workflows/promote.yml`
**Produces:** Argo Application `neovara-homepage-prod`; its namespace is added to the governance folder in
homelab-k8s.
**Learn:** promotion vs rebuild, PodDisruptionBudget, spreading replicas, rollback by revert.

- [ ] **1. Prod overlay:** 2 replicas on different nodes, PodDisruptionBudget, public `IngressRoute`
      (`web` entrypoint, no `tls`), no canary steps yet.
- [ ] **2. `promote.yml`:** manual, takes an app name, opens a PR copying staging's tag and digest to prod.
- [ ] **3. Check:** promote; staging and prod pods report the same image digest; the public URL works.
- [ ] **4. Practise a rollback:** revert the promotion PR and watch prod return to the previous digest.

### Phase 6: Gradual rollout

**Repo:** neovara-deploy
**Files:** prod overlay: canary steps, stable and canary Services, `TraefikService`, `AnalysisTemplate`;
homelab-k8s: a deploy and rollback section in a runbook
**Learn:** canary vs blue-green, weighted routing, analysis, abort vs rollback.

- [ ] **1. Canary at 25% and 50%,** split by Traefik, with manual pauses first.
- [ ] **2. Automatic checks:** a Job requesting the canary directly, then the Traefik 5xx ratio, where no
      traffic counts as a pass.
- [ ] **3. Abort when a version never becomes ready** (progress deadline).
- [ ] **4. Check:** promote an image that starts but returns 500s. It stops at 25% and traffic goes back to
      stable while the site stays up.
- [ ] **5. Runbook:** after an abort, revert the promotion PR, because git still names the bad version.
