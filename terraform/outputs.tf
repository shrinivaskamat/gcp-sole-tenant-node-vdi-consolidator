output "cloud_run_service_url" {
  description = "URL of the deployed Sole-Tenant Node Consolidation Cloud Run service"
  value       = google_cloud_run_v2_service.stn_consolidator.uri
}

output "service_account_email" {
  description = "Email of the least-privilege STN Consolidator Service Account"
  value       = google_service_account.stn_consolidator_sa.email
}

output "custom_iam_role_id" {
  description = "ID of the custom least-privilege Compute Engine STN IAM role"
  value       = google_project_iam_custom_role.stn_consolidator_role.id
}
