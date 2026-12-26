output "cluster_name" {
  description = "Name of the kind cluster."
  value       = kind_cluster.lab.name
}

output "kubeconfig_path" {
  description = "Kubeconfig for this cluster only. Use it with: export KUBECONFIG=<this path>"
  value       = kind_cluster.lab.kubeconfig_path
}

output "next_steps" {
  description = "Commands to look at the lab once it is up."
  value       = <<-EOT
    export KUBECONFIG=${kind_cluster.lab.kubeconfig_path}
    kubectl -n incident-lab get rollout,deployment,statefulset,job,pods
    kubectl -n incident-lab port-forward service/api 8000:8000
    kubectl -n monitoring port-forward service/prometheus-operated 9090:9090
  EOT
}
