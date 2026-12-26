variable "cluster_name" {
  description = "Name of the kind cluster. The kubectl context becomes kind-<name>."
  type        = string
  default     = "incident-lab"
}

variable "node_image" {
  description = "Node image, which sets the Kubernetes version. Pinned by digest, as the kind release notes recommend."
  type        = string
  default     = "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
}

# The three chart versions below are repeated in .github/workflows/ci.yml, which installs the
# same charts for the rollout rehearsal. scripts/validate_deploy.py fails if they drift apart.

variable "argo_rollouts_chart_version" {
  description = "Version of the argo-rollouts Helm chart (installs Argo Rollouts 1.11)."
  type        = string
  default     = "2.44.2"
}

variable "kube_prometheus_stack_chart_version" {
  description = "Version of the kube-prometheus-stack Helm chart (installs Prometheus Operator 0.96)."
  type        = string
  default     = "96.10.0"
}

variable "cert_manager_chart_version" {
  description = "Version of the cert-manager Helm chart."
  type        = string
  default     = "v1.22.0"
}

variable "enable_grafana" {
  description = "Also install the Grafana that ships with kube-prometheus-stack. Off by default to keep the lab small."
  type        = bool
  default     = false
}
