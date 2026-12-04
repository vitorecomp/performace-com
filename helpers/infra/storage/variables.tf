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
  description = "GCP region for the per-run GCS bus bucket."

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be a valid GCP region name (for example us-central1)."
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
  description = "Perfbench run identifier used for service account id and labels."

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{4,26}[a-z0-9]$", var.run_id))
    error_message = "run_id must be 6-28 lowercase alphanumeric or hyphen characters."
  }
}

variable "benchmark_slug" {
  type        = string
  description = "Benchmark slug recorded in labels and service account description."

  validation {
    condition     = can(regex("^[a-z0-9]+(-[a-z0-9]+)*$", var.benchmark_slug))
    error_message = "benchmark_slug must match ^[a-z0-9]+(-[a-z0-9]+)*$."
  }
}

variable "retention_days" {
  type        = number
  default     = 2
  description = "Lifecycle deletion age in days for objects in the ephemeral bus bucket."

  validation {
    condition     = var.retention_days >= 1 && var.retention_days <= 30
    error_message = "retention_days must be between 1 and 30."
  }
}

variable "iam_propagation_wait" {
  type        = string
  default     = "20s"
  description = "Wait duration after creating the VM service account and bucket IAM binding before creating instances."

  validation {
    condition     = can(regex("^[0-9]+s$", var.iam_propagation_wait))
    error_message = "iam_propagation_wait must be a duration in seconds (for example 20s)."
  }
}
