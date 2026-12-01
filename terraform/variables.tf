variable "tenancy_ocid" {
  description = "OCI tenancy OCID."
  type        = string
}

variable "user_ocid" {
  description = "OCI API-signing user OCID."
  type        = string
}

variable "fingerprint" {
  description = "Fingerprint for the OCI API-signing public key."
  type        = string
}

variable "private_key_path" {
  description = "Path to the normalized OCI API-signing private key on the Terraform runner."
  type        = string
}

variable "region" {
  description = "OCI home region for the tenancy."
  type        = string
  default     = "eu-amsterdam-1"
}

variable "compartment_ocid" {
  description = "Optional OCI compartment OCID. Leave empty to use the tenancy root compartment."
  type        = string
  default     = ""
}

variable "ssh_public_key" {
  description = "Public SSH key authorized for the ubuntu account on the VM."
  type        = string
}

variable "ssh_allowed_cidr" {
  description = "CIDR allowed to reach SSH. GitHub-hosted runners have changing IPs, so CI requires 0.0.0.0/0 unless using a fixed self-hosted runner."
  type        = string
}

variable "duckdns_domain" {
  description = "DuckDNS subdomain label without the .duckdns.org suffix."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", var.duckdns_domain))
    error_message = "Use a lowercase DuckDNS label containing letters, digits, or interior hyphens."
  }
}

variable "k3s_version" {
  description = "Pinned k3s release installed by cloud-init and bootstrap scripts."
  type        = string
  default     = "v1.37.2+k3s1"
}

variable "argocd_version" {
  description = "Pinned Argo CD release used to bootstrap the pull-based deployment controller."
  type        = string
  default     = "v3.6.3"
}

variable "git_repo_url" {
  description = "Public HTTPS URL of this repository. Argo CD pulls every application manifest from it."
  type        = string
  default     = "https://github.com/givilamer2/oracle-vm.git"
}

variable "git_branch" {
  description = "Git branch Argo CD tracks."
  type        = string
  default     = "main"
}
