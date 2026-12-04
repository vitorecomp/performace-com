output "bucket_name" {
  description = "Name of the ephemeral per-run GCS bus bucket."
  value       = google_storage_bucket.bus.name
}

output "bucket_url" {
  description = "gs:// URL of the ephemeral per-run GCS bus bucket."
  value       = google_storage_bucket.bus.url
}

output "service_account_email" {
  description = "Email of the least-privilege per-run VM service account (ready after IAM wait)."
  value       = google_service_account.vm.email
  depends_on  = [time_sleep.wait_iam_propagation]
}

output "service_account_id" {
  description = "Account ID of the least-privilege per-run VM service account."
  value       = google_service_account.vm.account_id
}

output "iam_binding_id" {
  description = "ID of the bucket IAM binding (for explicit VM dependency ordering)."
  value       = google_storage_bucket_iam_member.vm_bus_access.id
}
