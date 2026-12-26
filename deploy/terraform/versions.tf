terraform {
  required_version = ">= 1.9.0"

  # Exact versions, because no dependency lock file is committed yet. After the first
  # `terraform init`, commit .terraform.lock.hcl: it also pins the provider checksums.
  required_providers {
    kind = {
      source  = "tehcyx/kind"
      version = "0.13.0"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "3.3.0"
    }
  }
}
