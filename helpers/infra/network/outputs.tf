output "network_id" {
  description = "VPC network resource ID."
  value       = google_compute_network.vpc.id
}

output "network_name" {
  description = "VPC network name."
  value       = google_compute_network.vpc.name
}

output "subnet_id" {
  description = "Subnetwork resource ID."
  value       = google_compute_subnetwork.subnet.id
}

output "subnet_self_link" {
  description = "Subnetwork self link."
  value       = google_compute_subnetwork.subnet.self_link
}

output "subnet_name" {
  description = "Subnetwork name."
  value       = google_compute_subnetwork.subnet.name
}

output "router_name" {
  description = "Cloud Router name."
  value       = google_compute_router.router.name
}

output "nat_name" {
  description = "Cloud NAT name."
  value       = google_compute_router_nat.nat.name
}

output "nat_id" {
  description = "Cloud NAT resource ID (for explicit VM dependency ordering)."
  value       = google_compute_router_nat.nat.id
}

output "vm_tag" {
  description = "Common network tag applied to all perfbench VMs in this run."
  value       = local.vm_tag
}

output "sut_tag" {
  description = "Network tag for the SUT host."
  value       = local.sut_tag
}

output "loadgen_tag" {
  description = "Network tag for the load generator host."
  value       = local.loadgen_tag
}

output "dependency_tag" {
  description = "Network tag for the dependency host."
  value       = local.dependency_tag
}
