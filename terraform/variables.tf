variable "project_id" {
  description = "Google Cloud Project ID hosting the Sole-Tenant Nodes"
  type        = string
}

variable "region" {
  description = "GCP Region for Cloud Run, Eventarc, and Cloud Scheduler"
  type        = string
  default     = "us-central1"
}

variable "zone" {
  description = "Compute Engine Zone of the Sole-Tenant Node Group"
  type        = string
  default     = "us-central1-a"
}

variable "node_group_name" {
  description = "Name of the Sole-Tenant Node Group to monitor and consolidate"
  type        = string
  default     = "win11-vdi-stn-group"
}

variable "container_image" {
  description = "Artifact Registry container image URI for the STN Consolidator service"
  type        = string
}

variable "cpu_utilization_cap" {
  description = "Max target node vCPU utilization ratio (0.1 to 1.0, e.g., 0.85 leaves 15% headroom)"
  type        = number
  default     = 0.85
}

variable "memory_utilization_cap" {
  description = "Max target node memory utilization ratio (0.1 to 1.0, e.g., 0.85 leaves 15% headroom)"
  type        = number
  default     = 0.85
}

variable "min_nodes" {
  description = "Minimum number of Sole-Tenant Nodes to keep active in the Node Group"
  type        = number
  default     = 1
}

variable "dry_run" {
  description = "If true, logs bin-packing plans and savings without executing live migrations or node deletions"
  type        = bool
  default     = false
}

variable "schedule_cron" {
  description = "Cron schedule for periodic consolidation sweeps"
  type        = string
  default     = "*/15 * * * *"
}

variable "vdi_provider" {
  description = "Optional VDI broker integration: none | citrix | horizon | leostream"
  type        = string
  default     = "none"
}

variable "skip_active_sessions" {
  description = "If true, skip live-migrating VMs that currently have active VDI user sessions"
  type        = bool
  default     = false
}

variable "vdi_api_secret_id" {
  description = "Optional Secret Manager secret ID holding the VDI broker API token"
  type        = string
  default     = ""
}
