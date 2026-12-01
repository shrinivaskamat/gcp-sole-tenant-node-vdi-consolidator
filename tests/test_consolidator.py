"""Unit and integration tests for Sole-Tenant Node bin-packing and consolidation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import HTTPServer
import json
import threading
import unittest
import urllib.request

from src.audit_logger import BigQueryAuditLogger
from src.bin_packer import SoleTenantBinPacker
from src.controller import SoleTenantConsolidationController
from src.gcp_client import InMemorySimulatedComputeClient
from src.main import CloudRunRequestHandler, build_sample_windows_vdi_fleet
from src.models import (
    CpuOvercommitType,
    LicenseModel,
    MaintenancePolicy,
    ServerLicenseHistory,
    SoleTenantNode,
    VMInstance,
)
from src.vdi_provider import SimulatedVdiProvider, VdiSessionState


class SoleTenantConsolidatorTest(unittest.TestCase):

  def test_four_node_windows_vdi_fleet_consolidates_to_two_nodes(self) -> None:
    """Verifies 4 underutilized n2-node-80-640 nodes pack cleanly onto 2 nodes."""
    nodes = build_sample_windows_vdi_fleet()
    sim_client = InMemorySimulatedComputeClient(nodes)
    packer = SoleTenantBinPacker(
        cpu_utilization_cap=0.85,
        memory_utilization_cap=0.85,
        min_nodes=1,
    )
    controller = SoleTenantConsolidationController(
        compute_client=sim_client, bin_packer=packer
    )

    summary = controller.run_consolidation_cycle(
        project_id="demo-gcp-project",
        zone="us-central1-a",
        node_group="win11-vdi-stn-group",
        dry_run=False,
    )

    self.assertEqual(summary.plan.initial_node_count, 4)
    self.assertEqual(summary.plan.theoretical_min_nodes, 2)
    self.assertEqual(summary.plan.target_node_count, 2)
    self.assertEqual(
        summary.relinquished_nodes, ["stn-win-node-4", "stn-win-node-3"]
    )
    self.assertEqual(len(summary.executed_migrations), 3)
    self.assertAlmostEqual(summary.plan.total_monthly_savings_usd, 5577.20, places=2)

    # Confirm remaining 2 nodes hold all 7 VMs and respect 85% capacity limits
    remaining = sim_client.list_sole_tenant_nodes(
        "demo-gcp-project", "us-central1-a", "win11-vdi-stn-group"
    )
    self.assertEqual(len(remaining), 2)
    total_remaining_vms = sum(len(n.instances) for n in remaining)
    self.assertEqual(total_remaining_vms, 7)
    for node in remaining:
      self.assertLessEqual(node.used_nominal_vcpus, int(80 * 0.85))
      self.assertLessEqual(node.used_memory_mb, int(640 * 1024 * 0.85))

  def test_all_or_nothing_rule_prevents_partial_node_drain(self) -> None:
    """If 1 VM on a candidate node fits elsewhere but the 2nd VM does not, move 0 VMs."""
    zone = "us-central1-a"
    group = "stn-group"
    node_1 = SoleTenantNode(
        name="node-1",
        node_group=group,
        zone=zone,
        node_type="c2-node-60-240",
        server_id="srv-1",
        total_vcpus=60,
        total_memory_mb=240 * 1024,
        instances=[
            VMInstance(
                name="vm-big-1",
                zone=zone,
                vcpus=44,
                memory_mb=180 * 1024,
                node_name="node-1",
            )
        ],
    )
    node_2 = SoleTenantNode(
        name="node-2",
        node_group=group,
        zone=zone,
        node_type="c2-node-60-240",
        server_id="srv-2",
        total_vcpus=60,
        total_memory_mb=240 * 1024,
        instances=[
            # Small 4-vCPU VM could fit on node-1, but 20-vCPU VM cannot!
            VMInstance(
                name="vm-small-2a",
                zone=zone,
                vcpus=4,
                memory_mb=16 * 1024,
                node_name="node-2",
            ),
            VMInstance(
                name="vm-medium-2b",
                zone=zone,
                vcpus=20,
                memory_mb=80 * 1024,
                node_name="node-2",
            ),
        ],
    )

    packer = SoleTenantBinPacker(
        cpu_utilization_cap=0.90, memory_utilization_cap=0.90
    )
    plan = packer.build_consolidation_plan(
        project_id="p", zone=zone, node_group=group, nodes=[node_1, node_2]
    )
    self.assertEqual(plan.nodes_to_relinquish_count, 0)
    self.assertEqual(plan.total_migrations_count, 0)
    self.assertIn("node-2", plan.skipped_nodes_reasons)

  def test_cpu_overcommit_respects_min_node_cpus_and_memory(self) -> None:
    """Verifies CPU_OVERCOMMIT_TYPE_ENABLED checks both nominal vCPUs and minNodeCpus."""
    zone = "us-central1-a"
    group = "overcommit-group"
    node_1 = SoleTenantNode(
        name="node-1",
        node_group=group,
        zone=zone,
        node_type="n2-node-80-640",
        server_id="srv-1",
        total_vcpus=80,
        total_memory_mb=640 * 1024,
        cpu_overcommit_type=CpuOvercommitType.ENABLED,
        max_overcommit_factor=2.0,
        instances=[
            VMInstance(
                name="vm-1",
                zone=zone,
                vcpus=80,
                min_node_cpus=40,
                memory_mb=256 * 1024,
                node_name="node-1",
            )
        ],
    )
    node_2 = SoleTenantNode(
        name="node-2",
        node_group=group,
        zone=zone,
        node_type="n2-node-80-640",
        server_id="srv-2",
        total_vcpus=80,
        total_memory_mb=640 * 1024,
        cpu_overcommit_type=CpuOvercommitType.ENABLED,
        max_overcommit_factor=2.0,
        instances=[
            VMInstance(
                name="vm-2",
                zone=zone,
                vcpus=40,
                min_node_cpus=20,
                memory_mb=128 * 1024,
                node_name="node-2",
            )
        ],
    )

    packer = SoleTenantBinPacker(
        cpu_utilization_cap=0.85, memory_utilization_cap=0.85
    )
    plan = packer.build_consolidation_plan(
        project_id="p", zone=zone, node_group=group, nodes=[node_1, node_2]
    )
    # With overcommit=2.0 and cap=0.85:
    # max nominal = 80 * 2.0 * 0.85 = 136 vCPUs (80 + 40 = 120 <= 136)
    # max minNodeCpus = 80 * 0.85 = 68 physical vCPUs (40 + 20 = 60 <= 68)
    self.assertEqual(plan.nodes_to_relinquish_count, 1)
    self.assertEqual(plan.drain_plans[0].drained_node_name, "node-2")

  def test_microsoft_90_day_reassignment_rule_blocks_unlicensed_host(self) -> None:
    """Blocks moving a PER_CORE_BYOL VM to an unlicensed serverId within 90 days, while allowing PER_USER_VDA."""
    now = datetime(2026, 10, 16, tzinfo=timezone.utc)
    history = ServerLicenseHistory(
        license_pool_id="ms-win-svr-byol",
        assigned_server_ids={
            "srv-old-retired": now - timedelta(days=30),
            "srv-2": now - timedelta(days=10),
        },
    )
    # Customer only has 2 physical host licenses in the 90-day window (srv-old-retired & srv-2),
    # so srv-1 is NOT eligible for PER_CORE_BYOL!
    packer = SoleTenantBinPacker(
        cpu_utilization_cap=0.90,
        memory_utilization_cap=0.90,
        license_history=history,
        max_per_core_licensed_hosts=2,
    )

    target_node = SoleTenantNode(
        name="node-1",
        node_group="g",
        zone="z",
        node_type="n2-node-80-640",
        server_id="srv-1",
        total_vcpus=80,
        total_memory_mb=640 * 1024,
    )
    per_core_vm = VMInstance(
        name="win-svr-byol-vm",
        zone="z",
        vcpus=8,
        memory_mb=32 * 1024,
        node_name="node-2",
        license_model=LicenseModel.PER_CORE_BYOL,
    )
    win11_vda_vm = VMInstance(
        name="win11-vda-vm",
        zone="z",
        vcpus=8,
        memory_mb=32 * 1024,
        node_name="node-2",
        license_model=LicenseModel.PER_USER_VDA,
    )

    can_host_core, reason_core = packer.can_node_host_vm(
        target_node, per_core_vm, now=now
    )
    self.assertFalse(can_host_core)
    self.assertIn("90-day", reason_core)

    can_host_vda, _ = packer.can_node_host_vm(
        target_node, win11_vda_vm, now=now
    )
    self.assertTrue(can_host_vda)

  def test_delete_empty_node_safety_abort_when_not_empty(self) -> None:
    """Guarantees delete_empty_node raises RuntimeError if a VM is still on the node."""
    nodes = build_sample_windows_vdi_fleet()
    sim_client = InMemorySimulatedComputeClient(nodes)
    with self.assertRaises(RuntimeError):
      sim_client.delete_empty_node(
          project_id="demo-gcp-project",
          zone="us-central1-a",
          node_group="win11-vdi-stn-group",
          node_name="stn-win-node-4",
      )

  def test_cloud_run_http_server_scheduler_and_eventarc_endpoints(self) -> None:
    """Starts the local Cloud Run HTTP server and tests /healthz, Scheduler POST, and Eventarc POST."""
    server = HTTPServer(("127.0.0.1", 0), CloudRunRequestHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
      # 1. Test /healthz
      with opener.open(f"http://127.0.0.1:{port}/healthz") as resp:
        self.assertEqual(resp.status, 200)
        health = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(health["status"], "ok")

      # 2. Test Eventarc Cloud Audit Log payload (v1.compute.instances.delete)
      eventarc_payload = json.dumps({
          "protoPayload": {
              "serviceName": "compute.googleapis.com",
              "methodName": "v1.compute.instances.delete",
              "resourceName": "projects/my-prod-project/zones/us-central1-a/instances/win11-vm-99",
          },
          "node_group": "win11-vdi-stn-group",
          "simulate": True,
          "dry_run": False,
      }).encode("utf-8")
      req = urllib.request.Request(
          f"http://127.0.0.1:{port}/",
          data=eventarc_payload,
          headers={"Content-Type": "application/json"},
          method="POST",
      )
      with opener.open(req) as resp:
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data["project_id"], "my-prod-project")
        self.assertEqual(data["zone"], "us-central1-a")
        self.assertEqual(data["relinquished_nodes"], ["stn-win-node-4", "stn-win-node-3"])
        self.assertAlmostEqual(data["estimated_monthly_savings_usd"], 5577.20, places=2)
    finally:
      server.shutdown()
      server.server_close()

  def test_terminated_vdi_vm_reassigns_affinity_and_drains_node(self) -> None:
    """Stopped (TERMINATED) VMs from VDI Autoscale should be reassigned (AFFINITY_REASSIGN), not block node drain."""
    zone = "us-central1-a"
    group = "win11-vdi-stn-group"
    node_1 = SoleTenantNode(
        name="node-1",
        node_group=group,
        zone=zone,
        node_type="n2-node-80-640",
        server_id="srv-1",
        total_vcpus=80,
        total_memory_mb=640 * 1024,
        instances=[
            VMInstance(
                name="win11-active-01",
                zone=zone,
                vcpus=32,
                memory_mb=256 * 1024,
                node_name="node-1",
                status="RUNNING",
            )
        ],
    )
    node_2 = SoleTenantNode(
        name="node-2",
        node_group=group,
        zone=zone,
        node_type="n2-node-80-640",
        server_id="srv-2",
        total_vcpus=80,
        total_memory_mb=640 * 1024,
        instances=[
            VMInstance(
                name="win11-stopped-02",
                zone=zone,
                vcpus=16,
                memory_mb=128 * 1024,
                node_name="node-2",
                status="TERMINATED",
            )
        ],
    )
    sim_client = InMemorySimulatedComputeClient([node_1, node_2])
    packer = SoleTenantBinPacker(cpu_utilization_cap=0.85, memory_utilization_cap=0.85)
    controller = SoleTenantConsolidationController(
        compute_client=sim_client, bin_packer=packer
    )
    summary = controller.run_consolidation_cycle(
        project_id="projvdi-01", zone=zone, node_group=group, dry_run=False
    )

    self.assertEqual(summary.relinquished_nodes, ["node-2"])
    self.assertEqual(len(summary.executed_migrations), 1)
    self.assertEqual(summary.executed_migrations[0]["move_type"], "AFFINITY_REASSIGN")

  def test_bigquery_audit_logger_row_formatting(self) -> None:
    """Verifies BigQuery audit rows capture serverId transitions and per-node monthly savings."""
    bq_logger = BigQueryAuditLogger(project_id="projvdi-01", enabled=True)
    rows = bq_logger.build_audit_rows(
        project_id="projvdi-01",
        zone="us-central1-a",
        node_group="win11-vdi-stn-group",
        executed_migrations=[{
            "vm_name": "win11-vm-1",
            "move_type": "LIVE_MIGRATE",
            "from_node": "node-2",
            "from_server_id": "srv-2",
            "to_node": "node-1",
            "to_server_id": "srv-1",
            "os_family": "windows-11-x64-byol",
        }],
        relinquished_nodes=["node-2"],
        estimated_monthly_savings_usd=2788.60,
    )
    self.assertEqual(len(rows), 2)
    self.assertEqual(rows[0]["event_type"], "VM_MOVE")
    self.assertEqual(rows[0]["source_server_id"], "srv-2")
    self.assertEqual(rows[0]["target_server_id"], "srv-1")
    self.assertEqual(rows[1]["event_type"], "NODE_RELINQUISHED")
    self.assertAlmostEqual(rows[1]["estimated_monthly_savings_usd"], 2788.60, places=2)

  def test_vdi_provider_session_aware_skip_and_maintenance_mode(self) -> None:
    """Verifies VdiProviderAdapter skips nodes with active VDI sessions and toggles maintenance mode."""
    nodes = build_sample_windows_vdi_fleet()
    sim_client = InMemorySimulatedComputeClient(nodes)
    # Mark stn-win-node-4's VM as having 1 active user session, while stn-win-node-3 has 0 active sessions
    vdi_provider = SimulatedVdiProvider({
        "win10-hr-desktop-01": VdiSessionState(vm_name="win10-hr-desktop-01", active_sessions=1),
        "win11-finance-vdi-01": VdiSessionState(vm_name="win11-finance-vdi-01", active_sessions=0),
        "win11-finance-vdi-02": VdiSessionState(vm_name="win11-finance-vdi-02", active_sessions=0),
    })
    packer = SoleTenantBinPacker(
        cpu_utilization_cap=0.85,
        memory_utilization_cap=0.85,
        skip_active_sessions=True,
    )
    controller = SoleTenantConsolidationController(
        compute_client=sim_client,
        bin_packer=packer,
        vdi_provider=vdi_provider,
    )
    summary = controller.run_consolidation_cycle(
        project_id="projvdi-01",
        zone="us-central1-a",
        node_group="win11-vdi-stn-group",
        dry_run=False,
    )

    # stn-win-node-4 is skipped because win10-hr-desktop-01 has an active user;
    # stn-win-node-3 (0 active users) is drained and relinquished!
    self.assertEqual(summary.vdi_provider, "simulated")
    self.assertIn("stn-win-node-3", summary.relinquished_nodes)
    self.assertNotIn("stn-win-node-4", summary.relinquished_nodes)
    self.assertIn("stn-win-node-4", summary.plan.skipped_nodes_reasons)
    # Verify maintenance mode was enabled before move and disabled after move
    self.assertIn(("win11-finance-vdi-01", True), vdi_provider.maintenance_history)
    self.assertIn(("win11-finance-vdi-01", False), vdi_provider.maintenance_history)


if __name__ == "__main__":
  unittest.main()
