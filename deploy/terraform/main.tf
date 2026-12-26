# A complete Kubernetes lab on one laptop, with no cloud account:
#
#   1. a kind cluster (Kubernetes running in a Docker container)
#   2. the application image, built here and copied into the cluster
#   3. the three operators the manifests depend on: cert-manager, Argo Rollouts, Prometheus
#   4. the application itself: deploy/k8s/overlays/lab
#
# State is local on purpose. Everything here can be destroyed and rebuilt in minutes, and
# there is no team to share state with.

provider "kind" {}

# Helm talks to the cluster that is created below. Terraform configures this provider only
# after the cluster exists, because these values are not known before.
provider "helm" {
  kubernetes = {
    host                   = kind_cluster.lab.endpoint
    client_certificate     = kind_cluster.lab.client_certificate
    client_key             = kind_cluster.lab.client_key
    cluster_ca_certificate = kind_cluster.lab.cluster_ca_certificate
  }
}

locals {
  repo_root = abspath("${path.module}/../..")

  # Must match the image name in deploy/k8s/base and the tag in overlays/lab/kustomization.yaml.
  image = "incident-lab:dev"

  # Fingerprints of what goes into the image and of the manifests. A step below runs again
  # only when its fingerprint changes, so a second `terraform apply` changes nothing.
  image_files = concat(
    ["deploy/Dockerfile", "pyproject.toml", "uv.lock"],
    sort(fileset(local.repo_root, "src/**/*.py")),
  )
  image_hash = sha256(join("", [for f in local.image_files : filesha256("${local.repo_root}/${f}")]))

  manifest_files = sort(fileset(local.repo_root, "deploy/k8s/**/*.yaml"))
  manifest_hash  = sha256(join("", [for f in local.manifest_files : filesha256("${local.repo_root}/${f}")]))
}

# ---- 1. the cluster ----------------------------------------------------------------------------

resource "kind_cluster" "lab" {
  name       = var.cluster_name
  node_image = var.node_image
  # A file of its own under ~/.kube, so the default kubeconfig is left alone and nothing
  # with cluster credentials is written inside the repository.
  kubeconfig_path = pathexpand("~/.kube/${var.cluster_name}.kubeconfig")
  wait_for_ready  = true
}

# ---- 2. the image ------------------------------------------------------------------------------

# Terraform has no resource for "build an image with the local Docker", so this is a command.
# It runs when a file that goes into the image changes.
resource "terraform_data" "image" {
  triggers_replace = [local.image_hash]

  provisioner "local-exec" {
    working_dir = local.repo_root
    command     = "docker build --file deploy/Dockerfile --tag ${local.image} ."
  }
}

# A kind node cannot see the laptop's Docker images, so the image is copied into it.
resource "kind_load" "app" {
  image        = local.image
  cluster_name = kind_cluster.lab.name

  depends_on = [terraform_data.image]

  lifecycle {
    # Same tag, new content: load it again whenever the image was rebuilt.
    replace_triggered_by = [terraform_data.image]
  }
}

# ---- 3. the operators --------------------------------------------------------------------------

resource "helm_release" "cert_manager" {
  name             = "cert-manager"
  repository       = "https://charts.jetstack.io"
  chart            = "cert-manager"
  version          = var.cert_manager_chart_version
  namespace        = "cert-manager"
  create_namespace = true

  values = [yamlencode({
    # The chart does not install its own CRDs unless asked.
    crds = { enabled = true }
    # The CertExpiringSoon alert reads certmanager_certificate_expiration_timestamp_seconds and
    # selects on the certificate's own `namespace` label. Without honorLabels Prometheus keeps the
    # scrape target's namespace (cert-manager) and renames the certificate's to `exported_namespace`,
    # and the alert would match nothing.
    prometheus = { servicemonitor = { enabled = true, honorLabels = true } }
  })]

  # A ServiceMonitor needs the Prometheus Operator's CRDs to exist first.
  depends_on = [helm_release.kube_prometheus_stack]
}

resource "helm_release" "argo_rollouts" {
  name             = "argo-rollouts"
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-rollouts"
  version          = var.argo_rollouts_chart_version
  namespace        = "argo-rollouts"
  create_namespace = true

  values = [yamlencode({
    # The chart defaults to two controllers with leader election. One node needs one.
    controller = { replicas = 1 }
  })]
}

resource "helm_release" "kube_prometheus_stack" {
  # The generated PrometheusRule carries the label release=kube-prometheus-stack, and the
  # namespace is named in the AnalysisTemplate and the NetworkPolicies. Keep both.
  name             = "kube-prometheus-stack"
  repository       = "https://prometheus-community.github.io/helm-charts"
  chart            = "kube-prometheus-stack"
  version          = var.kube_prometheus_stack_chart_version
  namespace        = "monitoring"
  create_namespace = true
  timeout          = 600

  # Trimmed to what the lab uses: the operator, one Prometheus, kube-state-metrics, and the
  # kubelet scrape (container memory, for the MemoryNearLimit alert).
  values = [yamlencode({
    alertmanager = { enabled = false }
    grafana      = { enabled = var.enable_grafana }
    nodeExporter = { enabled = false }
    defaultRules = { create = false }

    # kind binds these control plane parts to the node's loopback address, where Prometheus
    # cannot reach them. Scraping them would only produce "target down".
    kubeApiServer         = { enabled = false }
    kubeControllerManager = { enabled = false }
    kubeScheduler         = { enabled = false }
    kubeEtcd              = { enabled = false }
    kubeProxy             = { enabled = false }
    coreDns               = { enabled = false }

    prometheus = {
      prometheusSpec = {
        # By default this Prometheus only picks up monitors and rules labelled with the Helm
        # release name. false means: pick up every one in the cluster.
        serviceMonitorSelectorNilUsesHelmValues = false
        ruleSelectorNilUsesHelmValues           = false
        retention                               = "6h"
        resources = {
          requests = { cpu = "100m", memory = "256Mi" }
          limits   = { memory = "768Mi" }
        }
      }
    }
  })]
}

# Teardown order, found by running `terraform destroy`: the Prometheus object carries a finalizer
# that only the operator can clear, and uninstalling the chart removes the operator at the same
# moment, then waits ten minutes for an object that can no longer go away. So on destroy the
# Prometheus object is deleted first, while its operator still runs. Terraform destroys this
# resource before the release because it depends on it. It does nothing on apply.
resource "terraform_data" "prometheus_teardown" {
  input = kind_cluster.lab.kubeconfig_path

  provisioner "local-exec" {
    when    = destroy
    command = "kubectl --namespace monitoring delete prometheus --all --wait --timeout=120s"
    environment = {
      KUBECONFIG = self.input
    }
    # A cluster that is already half gone must not block its own removal.
    on_failure = continue
  }

  depends_on = [helm_release.kube_prometheus_stack]
}

# ---- 4. the application ------------------------------------------------------------------------

# A command and not a Terraform resource on purpose. Providers that manage Kubernetes
# manifests read the cluster's API while planning, and during the first plan there is no
# cluster yet. `kubectl apply -k` is also exactly what CI and a person at a terminal run.
# It runs again when a manifest changes or the cluster is replaced.
resource "terraform_data" "lab" {
  triggers_replace = [local.manifest_hash, kind_cluster.lab.id]

  provisioner "local-exec" {
    command = "kubectl apply --kustomize ${local.repo_root}/deploy/k8s/overlays/lab"
    environment = {
      KUBECONFIG = kind_cluster.lab.kubeconfig_path
    }
  }

  # The manifests use custom resources of all three operators, and the pods need the image.
  depends_on = [
    helm_release.cert_manager,
    helm_release.argo_rollouts,
    helm_release.kube_prometheus_stack,
    kind_load.app,
  ]
}
