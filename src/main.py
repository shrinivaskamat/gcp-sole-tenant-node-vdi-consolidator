"""Cloud Run HTTP entrypoint and CLI runner for Sole-Tenant Node Consolidation."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from typing import Any, Dict, List

from src.audit_logger import BigQueryAuditLogger
from src.bin_packer import SoleTenantBinPacker
from src.controller import SoleTenantConsolidationController
from src.gcp_client import (
    GcpComputeEngineClient,
    InMemorySimulatedComputeClient,
)
from src.models import (
    CpuOvercommitType,
    LicenseModel,
    SoleTenantNode,
    VMInstance,
)
from src.vdi_provider import create_vdi_provider

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("stn-consolidator")


def build_sample_windows_vdi_fleet(
    zone: str = "us-central1-a", node_group: str = "win11-vdi-stn-group"
) -> List[SoleTenantNode]:
  """Creates a realistic 4-node `n2-node-80-640` fleet running Windows 10/11 VMs.

  Each physical node has 80 vCPUs and 640 GB (655,360 MB) RAM and costs $3.82/hr
  ($2,788.60/month) regardless of how few VMs run on it.
  """
  node_mem_mb = 640 * 1024  # 655,360 MB

  return [
      SoleTenantNode(
          name="stn-win-node-1",
          node_group=node_group,
          zone=zone,
          node_type="n2-node-80-640",
          server_id="srv-phys-aaa111",
          total_vcpus=80,
          total_memory_mb=node_mem_mb,
          cpu_overcommit_type=CpuOvercommitType.NONE,
          hourly_cost_usd=3.82,
          instances=[
              VMInstance(
                  name="win11-vdi-pool-01",
                  zone=zone,
                  vcpus=32,
                  memory_mb=256 * 1024,
                  node_name="stn-win-node-1",
                  os_family="windows-11-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
              VMInstance(
                  name="win11-vdi-pool-02",
                  zone=zone,
                  vcpus=16,
                  memory_mb=128 * 1024,
                  node_name="stn-win-node-1",
                  os_family="windows-11-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
          ],
      ),
      SoleTenantNode(
          name="stn-win-node-2",
          node_group=node_group,
          zone=zone,
          node_type="n2-node-80-640",
          server_id="srv-phys-bbb222",
          total_vcpus=80,
          total_memory_mb=node_mem_mb,
          cpu_overcommit_type=CpuOvercommitType.NONE,
          hourly_cost_usd=3.82,
          instances=[
              VMInstance(
                  name="win10-legacy-eng-01",
                  zone=zone,
                  vcpus=24,
                  memory_mb=192 * 1024,
                  node_name="stn-win-node-2",
                  os_family="windows-10-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
              VMInstance(
                  name="win11-vdi-pool-03",
                  zone=zone,
                  vcpus=16,
                  memory_mb=128 * 1024,
                  node_name="stn-win-node-2",
                  os_family="windows-11-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
          ],
      ),
      SoleTenantNode(
          name="stn-win-node-3",
          node_group=node_group,
          zone=zone,
          node_type="n2-node-80-640",
          server_id="srv-phys-ccc333",
          total_vcpus=80,
          total_memory_mb=node_mem_mb,
          cpu_overcommit_type=CpuOvercommitType.NONE,
          hourly_cost_usd=3.82,
          instances=[
              # Sparsely populated node: 2 small Windows 11 VMs (16 vCPUs, 128 GB total)
              VMInstance(
                  name="win11-finance-vdi-01",
                  zone=zone,
                  vcpus=8,
                  memory_mb=64 * 1024,
                  node_name="stn-win-node-3",
                  os_family="windows-11-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
              VMInstance(
                  name="win11-finance-vdi-02",
                  zone=zone,
                  vcpus=8,
                  memory_mb=64 * 1024,
                  node_name="stn-win-node-3",
                  os_family="windows-11-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
          ],
      ),
      SoleTenantNode(
          name="stn-win-node-4",
          node_group=node_group,
          zone=zone,
          node_type="n2-node-80-640",
          server_id="srv-phys-ddd444",
          total_vcpus=80,
          total_memory_mb=node_mem_mb,
          cpu_overcommit_type=CpuOvercommitType.NONE,
          hourly_cost_usd=3.82,
          instances=[
              # Only 1 single 16-vCPU VM left on this physical node — paying 100% node price!
              VMInstance(
                  name="win10-hr-desktop-01",
                  zone=zone,
                  vcpus=16,
                  memory_mb=128 * 1024,
                  node_name="stn-win-node-4",
                  os_family="windows-10-x64-byol",
                  license_model=LicenseModel.PER_USER_VDA,
              ),
          ],
      ),
  ]


def execute_consolidation_request(payload: Dict[str, Any]) -> Dict[str, Any]:
  """Handles a consolidation request from Cloud Scheduler, Eventarc, or CLI."""
  project_id = payload.get(
      "project_id", os.environ.get("GCP_PROJECT_ID", "demo-gcp-project")
  )
  zone = payload.get("zone", os.environ.get("STN_ZONE", "us-central1-a"))
  node_group = payload.get(
      "node_group", os.environ.get("STN_NODE_GROUP", "win11-vdi-stn-group")
  )
  dry_run = bool(
      payload.get(
          "dry_run",
          os.environ.get("DRY_RUN", "false").lower() == "true",
      )
  )
  simulate = bool(payload.get("simulate", False))
  cpu_cap = float(
      payload.get("cpu_utilization_cap", os.environ.get("CPU_CAP", "0.85"))
  )
  mem_cap = float(
      payload.get("memory_utilization_cap", os.environ.get("MEM_CAP", "0.85"))
  )
  min_nodes = int(payload.get("min_nodes", os.environ.get("MIN_NODES", "1")))
  vdi_provider_name = str(
      payload.get("vdi_provider", os.environ.get("VDI_PROVIDER", "none"))
  )
  skip_active_sessions = bool(
      payload.get(
          "skip_active_sessions",
          os.environ.get("SKIP_ACTIVE_SESSIONS", "false").lower() == "true",
      )
  )

  if simulate:
    compute_client = InMemorySimulatedComputeClient(
        build_sample_windows_vdi_fleet(zone=zone, node_group=node_group)
    )
  else:
    compute_client = GcpComputeEngineClient()

  packer = SoleTenantBinPacker(
      cpu_utilization_cap=cpu_cap,
      memory_utilization_cap=mem_cap,
      min_nodes=min_nodes,
      skip_active_sessions=skip_active_sessions,
  )
  audit_logger = BigQueryAuditLogger(
      project_id=project_id,
      enabled=(not simulate and not dry_run),
  )
  vdi_provider = create_vdi_provider(vdi_provider_name)
  controller = SoleTenantConsolidationController(
      compute_client=compute_client,
      bin_packer=packer,
      audit_logger=audit_logger,
      vdi_provider=vdi_provider,
  )
  summary = controller.run_consolidation_cycle(
      project_id=project_id,
      zone=zone,
      node_group=node_group,
      dry_run=dry_run,
  )
  return summary.to_dict()


class CloudRunRequestHandler(BaseHTTPRequestHandler):
  """Lightweight HTTP handler for Cloud Run (supports Cloud Scheduler & Eventarc)."""

  def do_GET(self) -> None:  # pylint: disable=invalid-name
    if self.path == "/healthz":
      self.send_response(200)
      self.send_header("Content-Type", "application/json")
      self.end_headers()
      self.wfile.write(json.dumps({"status": "ok"}).encode("utf-8"))
      return
    self.send_response(404)
    self.end_headers()

  def do_POST(self) -> None:  # pylint: disable=invalid-name
    content_length = int(self.headers.get("Content-Length", "0"))
    raw_body = self.rfile.read(content_length).decode("utf-8") if content_length else "{}"
    try:
      body = json.loads(raw_body) if raw_body else {}
      # Support Eventarc Cloud Audit Log CloudEvents wrapper (`protoPayload`)
      if "protoPayload" in body:
        resource_name = body["protoPayload"].get("resourceName", "")
        # Example: projects/my-proj/zones/us-central1-a/instances/vm-1
        parts = resource_name.split("/")
        if "projects" in parts and "zones" in parts:
          body["project_id"] = parts[parts.index("projects") + 1]
          body["zone"] = parts[parts.index("zones") + 1]

      result = execute_consolidation_request(body)
      self.send_response(200)
      self.send_header("Content-Type", "application/json")
      self.end_headers()
      self.wfile.write(json.dumps(result, indent=2).encode("utf-8"))
    except Exception as exc:  # pylint: disable=broad-except
      logger.exception("Error processing consolidation request")
      self.send_response(500)
      self.send_header("Content-Type", "application/json")
      self.end_headers()
      self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))


def main() -> None:
  parser = argparse.ArgumentParser(
      description="Sole-Tenant Node Continuous Monitoring & Bin-Packing Consolidator"
  )
  parser.add_argument("--project", default="demo-gcp-project", help="GCP Project ID")
  parser.add_argument("--zone", default="us-central1-a", help="Compute Engine Zone")
  parser.add_argument(
      "--node-group", default="win11-vdi-stn-group", help="Sole-Tenant Node Group name"
  )
  parser.add_argument(
      "--cpu-cap",
      type=float,
      default=0.85,
      help="Max target node vCPU utilization ratio (default: 0.85)",
  )
  parser.add_argument(
      "--mem-cap",
      type=float,
      default=0.85,
      help="Max target node memory utilization ratio (default: 0.85)",
  )
  parser.add_argument(
      "--min-nodes",
      type=int,
      default=1,
      help="Minimum nodes to retain in the node group",
  )
  parser.add_argument(
      "--vdi-provider",
      default="none",
      choices=["none", "citrix", "horizon", "leostream"],
      help="Optional VDI broker integration for session-aware consolidation",
  )
  parser.add_argument(
      "--skip-active-sessions",
      action="store_true",
      help="Skip live-migrating VMs that have active VDI user sessions",
  )
  parser.add_argument(
      "--dry-run",
      action="store_true",
      help="Calculate bin-packing plan without executing live migrations or node deletions",
  )
  parser.add_argument(
      "--simulate",
      action="store_true",
      help="Run against a realistic 4-node Windows 10/11 sole-tenant fleet in memory",
  )
  parser.add_argument(
      "--serve",
      action="store_true",
      help="Start the Cloud Run HTTP server on $PORT (default 8080)",
  )
  args = parser.parse_args()

  if args.serve:
    port = int(os.environ.get("PORT", "8080"))
    server = HTTPServer(("0.0.0.0", port), CloudRunRequestHandler)
    logger.info("Listening on port %d...", port)
    server.serve_forever()
    return

  result = execute_consolidation_request({
      "project_id": args.project,
      "zone": args.zone,
      "node_group": args.node_group,
      "cpu_utilization_cap": args.cpu_cap,
      "memory_utilization_cap": args.mem_cap,
      "min_nodes": args.min_nodes,
      "vdi_provider": args.vdi_provider,
      "skip_active_sessions": args.skip_active_sessions,
      "dry_run": args.dry_run,
      "simulate": args.simulate,
  })
  print(json.dumps(result, indent=2))


if __name__ == "__main__":
  main()
