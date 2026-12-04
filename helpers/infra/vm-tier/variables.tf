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
  description = "GCP region for network, storage, and instances."

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be a valid GCP region name (for example us-central1)."
  }
}

variable "zone" {
  type        = string
  description = "GCP zone inside var.region where all three VMs are placed."

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+-[a-z]$", var.zone))
    error_message = "zone must be a valid GCP zone name (for example us-central1-a)."
  }
}

variable "bucket_name" {
  type        = string
  description = "Globally unique GCS bucket name starting with perfbench-. No default."

  validation {
    condition     = startswith(var.bucket_name, "perfbench-") && can(regex("^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$", var.bucket_name))
    error_message = "bucket_name must start with 'perfbench-' and be a valid 3-63 char GCS bucket name."
  }
}

variable "run_id" {
  type        = string
  description = "Perfbench run identifier."

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{4,26}[a-z0-9]$", var.run_id))
    error_message = "run_id must be 6-28 lowercase alphanumeric or hyphen characters."
  }
}

variable "benchmark_slug" {
  type        = string
  description = "Benchmark slug."

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*$", var.benchmark_slug))
    error_message = "benchmark_slug must match ^[a-z0-9]+(-[a-z0-9]+)*$."
  }
}

variable "epoch" {
  type        = number
  default     = 1
  description = "Provisioning generation; incremented when machines are replaced."

  validation {
    condition     = var.epoch >= 1 && floor(var.epoch) == var.epoch
    error_message = "epoch must be an integer >= 1."
  }
}

variable "arch" {
  type        = string
  default     = "amd64"
  description = "Host CPU architecture (amd64 or arm64)."

  validation {
    condition     = contains(["amd64", "arm64"], var.arch)
    error_message = "arch must be 'amd64' or 'arm64'."
  }
}

variable "provisioning" {
  type        = string
  default     = "spot"
  description = "Compute provisioning model: spot or standard."

  validation {
    condition     = contains(["spot", "standard"], var.provisioning)
    error_message = "provisioning must be 'spot' or 'standard'."
  }
}

variable "sut_machine_type" {
  type        = string
  description = "GCE machine type for the SUT host."
}

variable "loadgen_machine_type" {
  type        = string
  description = "GCE machine type for the load generator host."
}

variable "dependency_machine_type" {
  type        = string
  description = "GCE machine type for the dependency host."
}

variable "dependency_ports" {
  type        = list(number)
  default     = []
  description = "TCP ports exposed by services running on the dependency host."
}

variable "boot_image" {
  type        = string
  default     = ""
  description = "Optional explicit boot image self-link or family. Defaults to Ubuntu 24.04 LTS for var.arch."
}

variable "boot_disk_type" {
  type        = string
  default     = ""
  description = "Optional explicit boot disk type. Defaults to hyperdisk-balanced for C4/N4/G4/M4/X4 and pd-balanced otherwise."
}

variable "boot_disk_size_gb" {
  type        = number
  default     = 50
  description = "Boot disk size in GiB."

  validation {
    condition     = var.boot_disk_size_gb >= 20 && var.boot_disk_size_gb <= 500
    error_message = "boot_disk_size_gb must be between 20 and 500."
  }
}

variable "max_run_duration_s" {
  type        = number
  default     = 5400
  description = "Hard auto-delete TTL in seconds for every VM (max 5400)."

  validation {
    condition     = var.max_run_duration_s >= 120 && var.max_run_duration_s <= 5400
    error_message = "max_run_duration_s must be between 120 and 5400."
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
  description = "TCP port exposed by the SUT."
}

variable "node_exporter_port" {
  type        = number
  default     = 9100
  description = "TCP port for Prometheus node_exporter."
}

variable "cgroup_exporter_port" {
  type        = number
  default     = 9101
  description = "TCP port for the perfbench cgroup exporter."
}
