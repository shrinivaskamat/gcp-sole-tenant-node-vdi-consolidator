"""Consolidation Controller for draining and relinquishing underutilized Sole-Tenant Nodes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional

from src.audit_logger import BigQueryAuditLogger
from src.bin_packer import SoleTenantBinPacker
from src.gcp_client import ComputeEngineAdapter
from src.models import ConsolidationPlan, LicenseModel, ServerLicenseHistory
from src.vdi_provider import NoOpVdiProvider, VdiProviderAdapter

logger = logging.getLogger(__name__)


@dataclass
class ExecutionSummary:
  """Result of running a Sole-Tenant Node consolidation cycle."""

  plan: ConsolidationPlan
  dry_run: bool
  vdi_provider: str = "none"
  executed_migrations: List[Dict[str, str]] = field(default_factory=list)
  relinquished_nodes: List[str] = field(default_factory=list)
  errors: List[str] = field(default_factory=list)

  def to_dict(self) -> Dict[str, Any]:
    return {
        "project_id": self.plan.project_id,
        "zone": self.plan.zone,
        "node_group": self.plan.node_group,
        "dry_run": self.dry_run,
        "vdi_provider": self.vdi_provider,
        "initial_node_count": self.plan.initial_node_count,
        "theoretical_min_nodes": self.plan.theoretical_min_nodes,
        "target_node_count": self.plan.target_node_count,
        "planned_nodes_to_relinquish": self.plan.nodes_to_relinquish_count,
        "planned_vm_migrations": self.plan.total_migrations_count,
        "estimated_monthly_savings_usd": self.plan.total_monthly_savings_usd,
        "executed_migrations": self.executed_migrations,
        "relinquished_nodes": self.relinquished_nodes,
        "skipped_nodes_reasons": self.plan.skipped_nodes_reasons,
        "errors": self.errors,
    }


class SoleTenantConsolidationController:
  """Orchestrates discovery, capacity-verified bin-packing, live migration, and node deletion."""

  def __init__(
      self,
      compute_client: ComputeEngineAdapter,
      bin_packer: SoleTenantBinPacker,
      license_history: Optional[ServerLicenseHistory] = None,
      audit_logger: Optional[BigQueryAuditLogger] = None,
      vdi_provider: Optional[VdiProviderAdapter] = None,
  ) -> None:
    self.compute_client = compute_client
    self.bin_packer = bin_packer
    self.license_history = license_history
    self.audit_logger = audit_logger
    self.vdi_provider = vdi_provider or NoOpVdiProvider()

  def run_consolidation_cycle(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      dry_run: bool = True,
      now: Optional[datetime] = None,
  ) -> ExecutionSummary:
    """Runs a complete discovery, bin-packing, live-migration, and node-relinquishment cycle."""
    if now is None:
      now = datetime.now(timezone.utc)

    nodes = self.compute_client.list_sole_tenant_nodes(
        project_id=project_id, zone=zone, node_group=node_group
    )
    all_vm_names = [vm.name for n in nodes for vm in n.instances]
    if all_vm_names:
      vdi_states = self.vdi_provider.get_machine_sessions(all_vm_names)
      for node in nodes:
        for vm in node.instances:
          if vm.name in vdi_states:
            vm.active_vdi_sessions = vdi_states[vm.name].active_sessions

    logger.info(
        "Discovered %d sole-tenant node(s) in group %s (%s/%s)",
        len(nodes),
        node_group,
        project_id,
        zone,
    )

    plan = self.bin_packer.build_consolidation_plan(
        project_id=project_id,
        zone=zone,
        node_group=node_group,
        nodes=nodes,
        now=now,
    )

    summary = ExecutionSummary(
        plan=plan, dry_run=dry_run, vdi_provider=self.vdi_provider.provider_name
    )
    if dry_run or not plan.drain_plans:
      return summary

    # Execute each NodeDrainPlan sequentially
    for drain_plan in plan.drain_plans:
      node_to_drain = drain_plan.drained_node_name
      drain_succeeded = True

      # Put all VMs on `node_to_drain` into VDI broker maintenance mode before moving
      for move in drain_plan.moves:
        self.vdi_provider.set_maintenance_mode(move.vm_name, True)

      for move in drain_plan.moves:
        # Live-verify target node still has capacity before migrating
        live_nodes = {
            n.name: n
            for n in self.compute_client.list_sole_tenant_nodes(
                project_id, zone, node_group
            )
        }
        source_node_live = live_nodes.get(move.source_node)
        target_node_live = live_nodes.get(move.target_node)

        if source_node_live is None or target_node_live is None:
          err = (
              f"Aborting drain of {node_to_drain}: source ({move.source_node}) or "
              f"target ({move.target_node}) node no longer found"
          )
          logger.error(err)
          summary.errors.append(err)
          drain_succeeded = False
          break

        vm_live = next(
            (v for v in source_node_live.instances if v.name == move.vm_name),
            None,
        )
        if vm_live is None:
          err = f"VM {move.vm_name} no longer found on source node {move.source_node}"
          logger.error(err)
          summary.errors.append(err)
          drain_succeeded = False
          break

        can_host, reason = self.bin_packer.can_node_host_vm(
            target_node_live, vm_live, now=now
        )
        if not can_host:
          err = (
              f"Pre-flight capacity check failed for VM {move.vm_name} -> "
              f"{move.target_node}: {reason}"
          )
          logger.error(err)
          summary.errors.append(err)
          drain_succeeded = False
          break

        migrated = self.compute_client.live_migrate_vm_to_node(
            project_id=project_id,
            zone=zone,
            vm_name=move.vm_name,
            target_node_name=move.target_node,
        )
        if not migrated:
          err = f"Live migration failed for VM {move.vm_name} -> {move.target_node}"
          logger.error(err)
          summary.errors.append(err)
          drain_succeeded = False
          break

        # Record physical serverId assignment if PER_CORE_BYOL
        if (
            move.license_model == LicenseModel.PER_CORE_BYOL
            and self.license_history is not None
        ):
          self.license_history.assigned_server_ids[move.target_server_id] = now

        summary.executed_migrations.append({
            "vm_name": move.vm_name,
            "move_type": move.move_type,
            "from_node": move.source_node,
            "from_server_id": move.source_server_id,
            "to_node": move.target_node,
            "to_server_id": move.target_server_id,
            "os_family": move.os_family,
        })

      if not drain_succeeded:
        continue

      # Verify 0 VMs remain on `node_to_drain` before relinquishing the node
      post_drain_nodes = {
          n.name: n
          for n in self.compute_client.list_sole_tenant_nodes(
              project_id, zone, node_group
          )
      }
      drained_node_obj = post_drain_nodes.get(node_to_drain)
      if drained_node_obj and len(drained_node_obj.instances) > 0:
        err = (
            f"Refusing to delete node {node_to_drain}: expected 0 VMs after drain, "
            f"found {len(drained_node_obj.instances)}"
        )
        logger.error(err)
        summary.errors.append(err)
        continue

      # Relinquish/delete the drained node so full-host billing stops immediately
      deleted = self.compute_client.delete_empty_node(
          project_id=project_id,
          zone=zone,
          node_group=node_group,
          node_name=node_to_drain,
      )
      if deleted:
        summary.relinquished_nodes.append(node_to_drain)
        # Relax node-name affinity back to node-group affinity and exit VDI maintenance mode
        for move in drain_plan.moves:
          self.compute_client.relax_vm_affinity_to_node_group(
              project_id=project_id,
              zone=zone,
              vm_name=move.vm_name,
              node_group=node_group,
          )
          self.vdi_provider.set_maintenance_mode(move.vm_name, False)
      else:
        summary.errors.append(f"Failed to delete drained node {node_to_drain}")

    if self.audit_logger is not None:
      self.audit_logger.log_consolidation_events(
          project_id=project_id,
          zone=zone,
          node_group=node_group,
          executed_migrations=summary.executed_migrations,
          relinquished_nodes=summary.relinquished_nodes,
          estimated_monthly_savings_usd=summary.plan.total_monthly_savings_usd,
          now=now,
      )

    return summary
