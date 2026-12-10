# content-pipeline

The code and manifests live in [Harsh-Upadhayay/content-pipeline](https://github.com/Harsh-Upadhayay/content-pipeline)
(`deploy/`). This folder holds only the Namespace (with the ESO opt-in label),
which the cluster repo owns. Both are synced by one Argo CD Application,
`k8s/argocd/apps/content-pipeline.yaml`.
