terraform {
  required_version = ">= 1.5.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

# 1. Least-Privilege Custom IAM Role for Sole-Tenant Node Consolidation
resource "google_project_iam_custom_role" "stn_consolidator_role" {
  role_id     = "stnConsolidatorController"
  title       = "Sole-Tenant Node Consolidator & Live Migration Controller"
  description = "Least-privilege role to inspect STNs, live-migrate VMs via affinity update, and delete empty nodes."
  permissions = [
    "compute.nodeGroups.get",
    "compute.nodeGroups.list",
    "compute.nodeGroups.deleteNodes",
    "compute.nodeTypes.get",
    "compute.instances.get",
    "compute.instances.list",
    "compute.instances.update",
    "compute.instances.setScheduling",
    "compute.machineTypes.get",
    "compute.zoneOperations.get",
    "compute.zoneOperations.list",
  ]
}

# 2. Dedicated Service Account for the Controller
resource "google_service_account" "stn_consolidator_sa" {
  account_id   = "stn-consolidator-sa"
  display_name = "Sole-Tenant Node Consolidation Controller SA"
}

resource "google_project_iam_member" "stn_custom_role_binding" {
  project = var.project_id
  role    = google_project_iam_custom_role.stn_consolidator_role.id
  member  = "serviceAccount:${google_service_account.stn_consolidator_sa.email}"
}

resource "google_project_iam_member" "stn_eventarc_receiver" {
  project = var.project_id
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.stn_consolidator_sa.email}"
}

resource "google_project_iam_member" "stn_bigquery_editor" {
  project = var.project_id
  role    = "roles/bigquery.dataEditor"
  member  = "serviceAccount:${google_service_account.stn_consolidator_sa.email}"
}

# 3. Cloud Run v2 Service (with 60-minute timeout for sequential VM live migrations)
resource "google_cloud_run_v2_service" "stn_consolidator" {
  name     = "stn-consolidator"
  location = var.region
  ingress  = "INGRESS_TRAFFIC_INTERNAL_ONLY"

  template {
    service_account                  = google_service_account.stn_consolidator_sa.email
    timeout                          = "3600s"
    max_instance_request_concurrency = 1

    scaling {
      min_instance_count = 0
      max_instance_count = 1 # Serialize consolidation runs per node group
    }

    containers {
      image = var.container_image

      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "STN_ZONE"
        value = var.zone
      }
      env {
        name  = "STN_NODE_GROUP"
        value = var.node_group_name
      }
      env {
        name  = "CPU_CAP"
        value = tostring(var.cpu_utilization_cap)
      }
      env {
        name  = "MEM_CAP"
        value = tostring(var.memory_utilization_cap)
      }
      env {
        name  = "MIN_NODES"
        value = tostring(var.min_nodes)
      }
      env {
        name  = "DRY_RUN"
        value = tostring(var.dry_run)
      }
      env {
        name  = "VDI_PROVIDER"
        value = var.vdi_provider
      }
      env {
        name  = "SKIP_ACTIVE_SESSIONS"
        value = tostring(var.skip_active_sessions)
      }
    }
  }
}

# Allow the Service Account to invoke the Cloud Run Service (from Scheduler & Eventarc)
resource "google_cloud_run_v2_service_iam_member" "invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.stn_consolidator.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.stn_consolidator_sa.email}"
}

# 4. Periodic Cloud Scheduler Trigger (Every 15 minutes)
resource "google_cloud_scheduler_job" "periodic_consolidation" {
  name             = "stn-periodic-consolidation-${var.node_group_name}"
  description      = "Periodically evaluates Sole-Tenant Node utilization, live-migrates VMs, and deletes empty nodes"
  schedule         = var.schedule_cron
  time_zone        = "Etc/UTC"
  attempt_deadline = "1800s"

  http_target {
    http_method = "POST"
    uri         = google_cloud_run_v2_service.stn_consolidator.uri
    body = base64encode(jsonencode({
      project_id             = var.project_id
      zone                   = var.zone
      node_group             = var.node_group_name
      cpu_utilization_cap    = var.cpu_utilization_cap
      memory_utilization_cap = var.memory_utilization_cap
      min_nodes              = var.min_nodes
      dry_run                = var.dry_run
    }))
    headers = {
      "Content-Type" = "application/json"
    }
    oidc_token {
      service_account_email = google_service_account.stn_consolidator_sa.email
    }
  }
}

# 5. Event-Driven Eventarc Trigger on VM Stop / Delete via Cloud Audit Logs
resource "google_eventarc_trigger" "on_vm_stop_or_delete" {
  name            = "stn-consolidate-on-vm-lifecycle"
  location        = "global"
  service_account = google_service_account.stn_consolidator_sa.email

  matching_criteria {
    attribute = "type"
    value     = "google.cloud.audit.log.v1.written"
  }
  matching_criteria {
    attribute = "serviceName"
    value     = "compute.googleapis.com"
  }
  matching_criteria {
    attribute = "methodName"
    value     = "v1.compute.instances.delete"
  }

  destination {
    cloud_run_service {
      service = google_cloud_run_v2_service.stn_consolidator.name
      region  = var.region
    }
  }
}

resource "google_eventarc_trigger" "on_vm_stop" {
  name            = "stn-consolidate-on-vm-stop"
  location        = "global"
  service_account = google_service_account.stn_consolidator_sa.email

  matching_criteria {
    attribute = "type"
    value     = "google.cloud.audit.log.v1.written"
  }
  matching_criteria {
    attribute = "serviceName"
    value     = "compute.googleapis.com"
  }
  matching_criteria {
    attribute = "methodName"
    value     = "v1.compute.instances.stop"
  }

  destination {
    cloud_run_service {
      service = google_cloud_run_v2_service.stn_consolidator.name
      region  = var.region
    }
  }
}

# 6. BigQuery Dataset for FinOps Savings & Microsoft 90-Day ServerId Audit Trail
resource "google_bigquery_dataset" "stn_audit" {
  dataset_id  = "stn_finops_audit"
  description = "Audit log of Sole-Tenant Node VM live migrations, physical serverId assignments, and node deletions"
  location    = "US"
}
