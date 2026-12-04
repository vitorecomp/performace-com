# Ephemeral zero-ingress private VPC network for a single perfbench run.
# No external IPs, no SSH/IAP ingress rules, outbound egress via Cloud NAT,
# Private Google Access enabled, and strict internal-only firewall rules
# between host roles using network tags (never external CIDR ranges).

locals {
  name_prefix = "perfbench-${var.run_id}"
  desc_prefix = "perfbench run ${var.run_id} (${var.benchmark_slug})"

  vm_tag         = "${local.name_prefix}-vm"
  sut_tag        = "${local.name_prefix}-sut"
  loadgen_tag    = "${local.name_prefix}-loadgen"
  dependency_tag = "${local.name_prefix}-dependency"
}

resource "google_compute_network" "vpc" {
  project                 = var.project_id
  name                    = "${local.name_prefix}-vpc"
  description             = "${local.desc_prefix} private vpc"
  auto_create_subnetworks = false
  routing_mode            = "REGIONAL"
}

resource "google_compute_subnetwork" "subnet" {
  project                  = var.project_id
  name                     = "${local.name_prefix}-subnet"
  description              = "${local.desc_prefix} private subnet"
  ip_cidr_range            = var.subnet_cidr
  region                   = var.region
  network                  = google_compute_network.vpc.id
  private_ip_google_access = true
}

resource "google_compute_router" "router" {
  project     = var.project_id
  name        = "${local.name_prefix}-router"
  description = "${local.desc_prefix} cloud router"
  region      = var.region
  network     = google_compute_network.vpc.id
}

resource "google_compute_router_nat" "nat" {
  project                            = var.project_id
  name                               = "${local.name_prefix}-nat"
  router                             = google_compute_router.router.name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"

  subnetwork {
    name                    = google_compute_subnetwork.subnet.id
    source_ip_ranges_to_nat = ["ALL_IP_RANGES"]
  }

  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

# Outbound internet egress through Cloud NAT for packages and container images.
resource "google_compute_firewall" "allow_egress" {
  project     = var.project_id
  name        = "${local.name_prefix}-allow-egress"
  description = "${local.desc_prefix} outbound egress"
  network     = google_compute_network.vpc.id
  direction   = "EGRESS"
  priority    = 1000

  destination_ranges = ["0.0.0.0/0"]
  target_tags        = [local.vm_tag]

  allow {
    protocol = "all"
  }
}

# Internal-only ingress: loadgen -> sut on SUT port and the two exporter ports.
# Using source_tags alone restricts traffic strictly to VMs inside this VPC with
# the loadgen tag; zero external ingress is permitted.
resource "google_compute_firewall" "loadgen_to_sut" {
  project     = var.project_id
  name        = "${local.name_prefix}-loadgen-to-sut"
  description = "${local.desc_prefix} loadgen to sut"
  network     = google_compute_network.vpc.id
  direction   = "INGRESS"
  priority    = 1000

  source_tags = [local.loadgen_tag]
  target_tags = [local.sut_tag]

  allow {
    protocol = "tcp"
    ports = distinct([
      tostring(var.sut_port),
      tostring(var.node_exporter_port),
      tostring(var.cgroup_exporter_port),
    ])
  }
}

# Internal-only ingress (vm-tier): sut and loadgen -> dependency on service
# ports and node_exporter port.
resource "google_compute_firewall" "to_dependency" {
  count = var.enable_dependency_firewall || length(var.dependency_ports) > 0 ? 1 : 0

  project     = var.project_id
  name        = "${local.name_prefix}-to-dependency"
  description = "${local.desc_prefix} sut and loadgen to dependency"
  network     = google_compute_network.vpc.id
  direction   = "INGRESS"
  priority    = 1000

  source_tags = [local.sut_tag, local.loadgen_tag]
  target_tags = [local.dependency_tag]

  allow {
    protocol = "tcp"
    ports = distinct(concat(
      [for p in var.dependency_ports : tostring(p)],
      [tostring(var.node_exporter_port)],
    ))
  }
}
