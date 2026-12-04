output "bucket_name" {
  description = "Ephemeral GCS bus bucket name."
  value       = module.storage.bucket_name
}

output "bus_url" {
  description = "GCS bus URL for this run."
  value       = local.bus_url
}

output "service_account_email" {
  description = "Least-privilege per-run VM service account email."
  value       = module.storage.service_account_email
}

output "network_name" {
  description = "Ephemeral VPC network name."
  value       = module.network.network_name
}

output "subnet_name" {
  description = "Ephemeral private subnet name."
  value       = module.network.subnet_name
}

output "router_name" {
  description = "Ephemeral Cloud Router name."
  value       = module.network.router_name
}

output "nat_name" {
  description = "Ephemeral Cloud NAT name."
  value       = module.network.nat_name
}

output "region" {
  description = "Provisioned GCP region."
  value       = var.region
}

output "zone" {
  description = "Provisioned GCP zone."
  value       = var.zone
}

output "epoch" {
  description = "Current provisioning epoch."
  value       = var.epoch
}

output "instances" {
  description = "Provisioned benchmark instances keyed by host role."
  value = {
    for role, inst in google_compute_instance.host : role => {
      name         = inst.name
      instance_id  = inst.instance_id
      zone         = inst.zone
      machine_type = inst.machine_type
      internal_ip  = inst.network_interface[0].network_ip
      provisioning = var.provisioning
    }
  }
}
