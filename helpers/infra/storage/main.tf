# Ephemeral per-run GCS control bus bucket and least-privilege VM service account.
# The service account can read and write only its own bucket and holds zero
# project-wide roles.

locals {
  labels = {
    "perfbench"           = "true"
    "perfbench-run"       = var.run_id
    "perfbench-benchmark" = substr(var.benchmark_slug, 0, 63)
  }
}

resource "google_storage_bucket" "bus" {
  project                     = var.project_id
  name                        = var.bucket_name
  location                    = upper(var.region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true
  labels                      = local.labels

  lifecycle_rule {
    condition {
      age = var.retention_days
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_service_account" "vm" {
  project      = var.project_id
  account_id   = "pb-${var.run_id}"
  display_name = "perfbench run ${var.run_id}"
  description  = "perfbench run ${var.run_id} (${var.benchmark_slug})"
}

# Bucket-scoped object admin only: reaches its own bucket and nothing else.
resource "google_storage_bucket_iam_member" "vm_bus_access" {
  bucket = google_storage_bucket.bus.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.vm.email}"
}

# Wait briefly for IAM and service-account propagation before VMs attach the account.
resource "time_sleep" "wait_iam_propagation" {
  depends_on      = [google_storage_bucket_iam_member.vm_bus_access]
  create_duration = var.iam_propagation_wait
}
