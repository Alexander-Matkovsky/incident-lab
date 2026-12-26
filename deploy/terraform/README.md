# Kubernetes lab on a laptop

Builds everything the manifests in `deploy/k8s` need, with no cloud account: a kind cluster, the application image, cert-manager, Argo Rollouts, a trimmed kube-prometheus-stack, then `overlays/lab`.

You need Docker running, plus `terraform` (1.9 or newer) and `kubectl` on the PATH. The kind provider creates the cluster itself, so the `kind` command is not required.

```sh
terraform -chdir=deploy/terraform init
terraform -chdir=deploy/terraform apply      # the first run pulls images and takes a few minutes
terraform -chdir=deploy/terraform output -raw next_steps
terraform -chdir=deploy/terraform destroy    # deletes the cluster and everything in it
```

`destroy` leaves one file behind, `~/.kube/incident-lab.kubeconfig`: the kind provider writes it and does not remove it.

State is a local file and is not committed: the lab is disposable. Versions are pinned in `versions.tf` and `variables.tf`. No ingress controller is installed, so reach the API with the port-forward shown by `next_steps`. After a code change, `apply` rebuilds and reloads the image; change the image tag to release it as a canary.
