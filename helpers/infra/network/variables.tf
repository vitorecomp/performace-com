variable "project_id" {
  type        = string
  description = "GCP project ID. Must be provided explicitly; no default."

  validation {
    condition     = length(trimspace(var.project_id)) > 0
    error_message = "project_id must be a non-empty GCP project ID."
  }
}

variable "region" {
  type        = string
  description = "GCP region for the ephemeral subnet, Cloud Router, and Cloud NAT."

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be a valid GCP region name (for example us-central1)."
  }
}

variable "run_id" {
  type        = string
  description = "Perfbench run identifier used to name and tag all resources."

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{4,26}[a-z0-9]$", var.run_id))
    error_message = "run_id must be 6-28 lowercase alphanumeric or hyphen characters."
  }
}

variable "benchmark_slug" {
  type        = string
  description = "Benchmark slug recorded in resource descriptions."

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*$", var.benchmark_slug))
    error_message = "benchmark_slug must match ^[a-z0-9]+(-[a-z0-9]+)*$."
  }
}

variable "subnet_cidr" {
  type        = string
  default     = "10.42.0.0/24"
  description = "RFC1918 CIDR range for the private per-run subnet."
}

variable "sut_port" {
  type        = number
  default     = 8080
  description = "TCP port exposed by the SUT on the private network."
}

variable "node_exporter_port" {
  type        = number
  default     = 9100
  description = "TCP port for Prometheus node_exporter."
}

variable "cgroup_exporter_port" {
  type        = number
  default     = 9101
  description = "TCP port for the perfbench cgroup exporter on the SUT host."
}

variable "enable_dependency_firewall" {
  type        = bool
  default     = false
  description = "Whether to create the internal firewall rule to the dependency host (vm-tier)."
}

variable "dependency_ports" {
  type        = list(number)
  default     = []
  description = "Optional TCP ports exposed by the dependency host (vm-tier topology)."
}
