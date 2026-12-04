# Root Terraform module for the 3-VM topology (vm-tier): SUT + loadgen + dependency.
# Ephemeral per-run VPC, subnet, Cloud Router/NAT, GCS bus bucket, least-privilege
# service account, and the three shielded private instances.

locals {
  is_spot            = var.provisioning == "spot"
  provisioning_model = local.is_spot ? "SPOT" : "STANDARD"
  hyperdisk_prefixes = ["c4-", "c4a-", "c4d-", "n4-", "g4-", "m4-", "x4-"]

  boot_image_resolved = (
    var.boot_image != ""
    ? var.boot_image
    : (
      var.arch == "arm64"
      ? "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-arm64"
      : "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64"
    )
  )

  common_labels = {
    "perfbench"           = "true"
    "perfbench-run"       = var.run_id
    "perfbench-benchmark" = substr(var.benchmark_slug, 0, 63)
  }

  bus_url = "gs://${module.storage.bucket_name}/runs/${var.run_id}"

  hosts = {
    sut = {
      machine_type = var.sut_machine_type
      role_tag     = module.network.sut_tag
    }
    loadgen = {
      machine_type = var.loadgen_machine_type
      role_tag     = module.network.loadgen_tag
    }
    dependency = {
      machine_type = var.dependency_machine_type
      role_tag     = module.network.dependency_tag
    }
  }

  host_disk_type = {
    for role, cfg in local.hosts : role => (
      var.boot_disk_type != ""
      ? var.boot_disk_type
      : (
        anytrue([for p in local.hyperdisk_prefixes : startswith(cfg.machine_type, p)])
        ? "hyperdisk-balanced"
        : "pd-balanced"
      )
    )
  }
}

module "network" {
  source = "../network"

  project_id                 = var.project_id
  region                     = var.region
  run_id                     = var.run_id
  benchmark_slug             = var.benchmark_slug
  subnet_cidr                = var.subnet_cidr
  sut_port                   = var.sut_port
  node_exporter_port         = var.node_exporter_port
  cgroup_exporter_port       = var.cgroup_exporter_port
  enable_dependency_firewall = true
  dependency_ports           = var.dependency_ports
}

module "storage" {
  source = "../storage"

  project_id     = var.project_id
  region         = var.region
  bucket_name    = var.bucket_name
  run_id         = var.run_id
  benchmark_slug = var.benchmark_slug
}

resource "google_compute_instance" "host" {
  for_each = local.hosts

  project      = var.project_id
  name         = "perfbench-${var.run_id}-e${var.epoch}-${each.key}"
  description  = "perfbench run ${var.run_id} (${var.benchmark_slug}) role=${each.key} epoch=${var.epoch}"
  machine_type = each.value.machine_type
  zone         = var.zone
  tags         = [module.network.vm_tag, each.value.role_tag]

  labels = merge(local.common_labels, {
    "perfbench-role"  = each.key
    "perfbench-epoch" = tostring(var.epoch)
  })

  allow_stopping_for_update = true

  boot_disk {
    auto_delete = true
    initialize_params {
      image                  = local.boot_image_resolved
      type                   = local.host_disk_type[each.key]
      size                   = var.boot_disk_size_gb
      provisioned_iops       = startswith(local.host_disk_type[each.key], "hyperdisk") ? 3000 : null
      provisioned_throughput = startswith(local.host_disk_type[each.key], "hyperdisk") ? 140 : null
      labels = merge(local.common_labels, {
        "perfbench-role" = each.key
      })
    }
  }

  # Private NIC only (no access_config block => no external IP address).
  network_interface {
    subnetwork = module.network.subnet_self_link
    nic_type   = "GVNIC"
  }

  scheduling {
    provisioning_model          = local.provisioning_model
    preemptible                 = local.is_spot
    automatic_restart           = false
    on_host_maintenance         = "TERMINATE"
    instance_termination_action = "DELETE"

    max_run_duration {
      seconds = var.max_run_duration_s
    }
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  service_account {
    email  = module.storage.service_account_email
    scopes = ["https://www.googleapis.com/auth/devstorage.read_write"]
  }

  metadata = {
    block-project-ssh-keys = "TRUE"
    enable-oslogin         = "TRUE"
    startup-script         = file("${path.module}/../bootstrap.sh")
    perfbench-role         = each.key
    perfbench-bus          = local.bus_url
    perfbench-run-id       = var.run_id
    perfbench-epoch        = tostring(var.epoch)
  }

  depends_on = [
    module.network,
    module.storage,
  ]
}
