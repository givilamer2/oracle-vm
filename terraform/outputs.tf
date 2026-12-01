output "public_ip" {
  description = "Public IPv4 address of the Oracle VM."
  value       = oci_core_instance.campus.public_ip
}

output "game_url" {
  description = "Public HTTPS URL of the game."
  value       = "https://${local.domain_name}"
}

output "monitor_url" {
  description = "Public HTTPS URL of the Beszel monitor."
  value       = "https://${local.domain_name}:9443"
}

output "argocd_url" {
  description = "Public HTTPS URL of the Argo CD UI."
  value       = "https://${local.domain_name}:9444"
}

output "duckdns_domain" {
  description = "DuckDNS label that should resolve to public_ip."
  value       = var.duckdns_domain
}
