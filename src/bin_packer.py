"""Multi-dimensional Best-Fit Decreasing (BFD) bin-packing solver for Sole-Tenant Nodes.

Verifies before any VM move that:
1. Target node has sufficient physical memory (never overcommitted) within safety headroom.
2. Target node has sufficient vCPUs (accounting for CPU_OVERCOMMIT_TYPE_NONE or
   CPU_OVERCOMMIT_TYPE_ENABLED up to 2.0x and guaranteed minNodeCpus).
3. All VMs on a candidate node can be 100% evacuated (All-or-Nothing rule: partial drains
   save $0 because GCP bills 100% of a node even with 1 VM remaining).
4. Windows 10/11 VDA (per-user) vs Windows Server BYOL (per-core 90-day serverId rule)
   licensing constraints are respected.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
import math
from typing import Dict, List, Optional, Tuple

from src.models import (
    ConsolidationPlan,
    CpuOvercommitType,
    LicenseModel,
    MaintenancePolicy,
    MigrationMove,
    NodeDrainPlan,
    ServerLicenseHistory,
    SoleTenantNode,
    VMInstance,
)


class SoleTenantBinPacker:
  """Computes safe, deterministic VM live-migration plans to minimize Sole-Tenant Nodes."""

  def __init__(
      self,
      cpu_utilization_cap: float = 0.85,
      memory_utilization_cap: float = 0.85,
      min_nodes: int = 1,
      maintenance_policy: MaintenancePolicy = MaintenancePolicy.DEFAULT,
      license_history: Optional[ServerLicenseHistory] = None,
      max_per_core_licensed_hosts: int = 100,
      skip_active_sessions: bool = False,
  ) -> None:
    if not (0.1 <= cpu_utilization_cap <= 1.0):
      raise ValueError("cpu_utilization_cap must be between 0.1 and 1.0")
    if not (0.1 <= memory_utilization_cap <= 1.0):
      raise ValueError("memory_utilization_cap must be between 0.1 and 1.0")
    self.cpu_utilization_cap = cpu_utilization_cap
    self.memory_utilization_cap = memory_utilization_cap
    self.min_nodes = max(1, min_nodes)
    self.maintenance_policy = maintenance_policy
    self.license_history = license_history
    self.max_per_core_licensed_hosts = max_per_core_licensed_hosts
    self.skip_active_sessions = skip_active_sessions

  def can_node_host_vm(
      self,
      node: SoleTenantNode,
      vm: VMInstance,
      now: Optional[datetime] = None,
  ) -> Tuple[bool, str]:
    """Strictly verifies whether `node` has enough spare capacity and compliance to host `vm`."""
    if node.status != "READY":
      return False, f"Target node {node.name} status is {node.status} (not READY)"

    # 1. Verify Memory Capacity (Memory is NEVER overcommitted on Sole-Tenant Nodes)
    max_usable_mem_mb = int(node.total_memory_mb * self.memory_utilization_cap)
    projected_mem_mb = node.used_memory_mb + vm.memory_mb
    if projected_mem_mb > max_usable_mem_mb:
      return (
          False,
          f"Insufficient memory on {node.name}: projected {projected_mem_mb} MB > "
          f"usable cap {max_usable_mem_mb} MB (total {node.total_memory_mb} MB)",
      )

    # 2. Verify vCPU Capacity (accounting for CPU Overcommit if enabled)
    if node.cpu_overcommit_type == CpuOvercommitType.ENABLED:
      overcommit_factor = max(1.0, min(2.0, node.max_overcommit_factor))
      max_nominal_vcpus = int(
          node.total_vcpus * overcommit_factor * self.cpu_utilization_cap
      )
      max_guaranteed_physical_vcpus = int(
          node.total_vcpus * self.cpu_utilization_cap
      )
      projected_nominal = node.used_nominal_vcpus + vm.vcpus
      projected_min_physical = node.used_min_physical_vcpus + vm.effective_min_cpus
      if projected_nominal > max_nominal_vcpus:
        return (
            False,
            f"Insufficient overcommitted vCPUs on {node.name}: "
            f"{projected_nominal} > {max_nominal_vcpus}",
        )
      if projected_min_physical > max_guaranteed_physical_vcpus:
        return (
            False,
            f"Insufficient guaranteed physical minNodeCpus on {node.name}: "
            f"{projected_min_physical} > {max_guaranteed_physical_vcpus}",
        )
    else:
      max_usable_vcpus = int(node.total_vcpus * self.cpu_utilization_cap)
      projected_vcpus = node.used_nominal_vcpus + vm.vcpus
      if projected_vcpus > max_usable_vcpus:
        return (
            False,
            f"Insufficient vCPUs on {node.name}: projected {projected_vcpus} > "
            f"usable cap {max_usable_vcpus} (total {node.total_vcpus})",
        )

    # 3. Verify Microsoft 90-Day Physical Server Reassignment Rule for PER_CORE_BYOL VMs
    # Note: Windows 10/11 Enterprise E3/E5 / VDA Per-User (LicenseModel.PER_USER_VDA)
    # is licensed per user and does NOT trigger per-host 90-day lock violations.
    if (
        vm.license_model == LicenseModel.PER_CORE_BYOL
        and self.license_history is not None
    ):
      if not self.license_history.is_server_eligible(
          target_server_id=node.server_id,
          max_licensed_hosts=self.max_per_core_licensed_hosts,
          now=now,
      ):
        return (
            False,
            f"Moving PER_CORE_BYOL VM {vm.name} to serverId {node.server_id} "
            "would exceed Microsoft 90-day physical host reassignment limit",
        )

    return True, "OK"

  def residual_score_after_placement(
      self, node: SoleTenantNode, vm: VMInstance
  ) -> float:
    """Computes residual free space score in [0, 1] after placing `vm` on `node`.

    Lower score = tighter fit (Best-Fit Decreasing preference).
    """
    usable_mem = node.total_memory_mb * self.memory_utilization_cap
    overcommit = (
        max(1.0, node.max_overcommit_factor)
        if node.cpu_overcommit_type == CpuOvercommitType.ENABLED
        else 1.0
    )
    usable_cpu = node.total_vcpus * overcommit * self.cpu_utilization_cap

    rem_mem_ratio = (usable_mem - (node.used_memory_mb + vm.memory_mb)) / max(
        1.0, usable_mem
    )
    rem_cpu_ratio = (usable_cpu - (node.used_nominal_vcpus + vm.vcpus)) / max(
        1.0, usable_cpu
    )
    # Best-fit minimizes the bottleneck residual capacity
    return min(rem_mem_ratio, rem_cpu_ratio)

  def compute_theoretical_min_nodes(
      self, nodes: List[SoleTenantNode]
  ) -> int:
    """Calculates the theoretical lower bound on sole-tenant nodes required."""
    if not nodes:
      return 0
    sample = nodes[0]
    overcommit = (
        max(1.0, sample.max_overcommit_factor)
        if sample.cpu_overcommit_type == CpuOvercommitType.ENABLED
        else 1.0
    )
    usable_cpu_per_node = max(
        1, int(sample.total_vcpus * overcommit * self.cpu_utilization_cap)
    )
    usable_min_cpu_per_node = max(
        1, int(sample.total_vcpus * self.cpu_utilization_cap)
    )
    usable_mem_per_node = max(
        1, int(sample.total_memory_mb * self.memory_utilization_cap)
    )

    total_vcpus = sum(n.used_nominal_vcpus for n in nodes)
    total_min_cpus = sum(n.used_min_physical_vcpus for n in nodes)
    total_mem_mb = sum(n.used_memory_mb for n in nodes)

    min_by_cpu = math.ceil(total_vcpus / usable_cpu_per_node)
    min_by_min_cpu = math.ceil(total_min_cpus / usable_min_cpu_per_node)
    min_by_mem = math.ceil(total_mem_mb / usable_mem_per_node)

    return max(self.min_nodes, min_by_cpu, min_by_min_cpu, min_by_mem)

  def build_consolidation_plan(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      nodes: List[SoleTenantNode],
      now: Optional[datetime] = None,
  ) -> ConsolidationPlan:
    """Generates a deterministic, All-or-Nothing multi-node drain and bin-packing plan."""
    working_nodes: List[SoleTenantNode] = copy.deepcopy(nodes)
    theoretical_min = self.compute_theoretical_min_nodes(working_nodes)

    plan = ConsolidationPlan(
        project_id=project_id,
        zone=zone,
        node_group=node_group,
        initial_node_count=len(working_nodes),
        theoretical_min_nodes=theoretical_min,
        target_node_count=len(working_nodes),
    )

    if len(working_nodes) <= self.min_nodes:
      return plan

    # First: check if any nodes are ALREADY completely empty (0 VMs) and can be immediately deleted!
    already_empty = [
        n for n in working_nodes if len(n.instances) == 0 and n.status == "READY"
    ]
    for empty_node in already_empty:
      if len(working_nodes) <= self.min_nodes:
        break
      plan.drain_plans.append(
          NodeDrainPlan(
              drained_node_name=empty_node.name,
              drained_server_id=empty_node.server_id,
              node_group=node_group,
              zone=zone,
              moves=[],
              estimated_hourly_savings_usd=empty_node.hourly_cost_usd,
          )
      )
      working_nodes = [n for n in working_nodes if n.name != empty_node.name]

    # Second: Iteratively try to drain the least-loaded node onto the remaining nodes
    # using Best-Fit Decreasing (BFD).
    attempted_node_names = set()
    while len(working_nodes) > self.min_nodes:
      # Sort candidate nodes ascending by (dominant_utilization, len(instances), name)
      candidates = [
          n for n in working_nodes if n.name not in attempted_node_names
      ]
      if not candidates:
        break

      # Prioritize draining nodes with 0 active VDI sessions first, then lowest utilization
      candidates.sort(
          key=lambda n: (
              sum(v.active_vdi_sessions for v in n.instances),
              n.dominant_utilization,
              len(n.instances),
              n.name,
          )
      )
      candidate = candidates[0]
      attempted_node_names.add(candidate.name)

      # Check if any VM on candidate has a migration blocker
      if self.maintenance_policy == MaintenancePolicy.RESTART_IN_PLACE:
        plan.skipped_nodes_reasons[candidate.name] = (
            "Node group maintenance policy is RESTART_IN_PLACE; live migration disabled"
        )
        continue

      blocker_found = False
      for vm in candidate.instances:
        if self.skip_active_sessions and vm.active_vdi_sessions > 0:
          plan.skipped_nodes_reasons[candidate.name] = (
              f"VM {vm.name} has {vm.active_vdi_sessions} active VDI session(s) "
              "(skip_active_sessions=True)"
          )
          blocker_found = True
          break
        reason = vm.migration_blocker_reason()
        if reason:
          plan.skipped_nodes_reasons[candidate.name] = (
              f"Immovable VM {vm.name}: {reason}"
          )
          blocker_found = True
          break
      if blocker_found:
        continue

      # Simulate draining `candidate` onto a deep copy of the other remaining nodes
      other_nodes_sim = copy.deepcopy(
          [n for n in working_nodes if n.name != candidate.name]
      )
      # Sort VMs on candidate in DECREASING order of resource demand (Best-Fit Decreasing)
      vms_to_move = sorted(
          candidate.instances,
          key=lambda v: (
              max(
                  v.vcpus / max(1, candidate.total_vcpus),
                  v.memory_mb / max(1, candidate.total_memory_mb),
              ),
              v.memory_mb,
              v.vcpus,
          ),
          reverse=True,
      )

      candidate_moves: List[MigrationMove] = []
      all_vms_fit = True
      failure_reason = ""

      for vm in vms_to_move:
        best_target: Optional[SoleTenantNode] = None
        best_score = float("inf")

        for target_node in other_nodes_sim:
          can_host, _ = self.can_node_host_vm(target_node, vm, now=now)
          if can_host:
            score = self.residual_score_after_placement(target_node, vm)
            if score < best_score:
              best_score = score
              best_target = target_node

        if best_target is None:
          all_vms_fit = False
          failure_reason = (
              f"Could not fit VM {vm.name} ({vm.vcpus} vCPU, {vm.memory_mb} MB) "
              "onto any remaining sole-tenant node within safety headroom"
          )
          break

        # Commit placement in the simulation
        moved_vm = copy.deepcopy(vm)
        moved_vm.node_name = best_target.name
        best_target.instances.append(moved_vm)
        candidate_moves.append(
            MigrationMove(
                vm_name=vm.name,
                zone=zone,
                source_node=candidate.name,
                source_server_id=candidate.server_id,
                target_node=best_target.name,
                target_server_id=best_target.server_id,
                vcpus=vm.vcpus,
                memory_mb=vm.memory_mb,
                os_family=vm.os_family,
                license_model=vm.license_model,
                move_type=(
                    "LIVE_MIGRATE"
                    if vm.requires_live_migration
                    else "AFFINITY_REASSIGN"
                ),
            )
        )

      if all_vms_fit:
        # All VMs on `candidate` fit onto `other_nodes_sim`! Commit the drain plan.
        plan.drain_plans.append(
            NodeDrainPlan(
                drained_node_name=candidate.name,
                drained_server_id=candidate.server_id,
                node_group=node_group,
                zone=zone,
                moves=candidate_moves,
                estimated_hourly_savings_usd=candidate.hourly_cost_usd,
            )
        )
        working_nodes = other_nodes_sim
      else:
        plan.skipped_nodes_reasons[candidate.name] = failure_reason

    plan.target_node_count = len(working_nodes)
    return plan
