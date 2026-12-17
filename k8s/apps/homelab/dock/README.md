# dock

The code and manifests live in [Harsh-Upadhayay/desk-dock](https://github.com/Harsh-Upadhayay/desk-dock)
(`deploy/`). This folder holds only the Namespace (with the ESO opt-in label),
which the cluster repo owns. Both are synced by one Argo CD Application,
`k8s/argocd/apps/dock.yaml`.

Reach: `dock.in.neovara.uk` and `ntfy.in.neovara.uk` through Traefik, plus one LAN-only
hostPort (192.168.1.24:8780 on k3s-worker-3) for the desk tablet, which is not on the tailnet.
