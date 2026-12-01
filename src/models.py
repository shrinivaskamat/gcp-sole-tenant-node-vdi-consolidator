"""Data models for Sole-Tenant Node (STN) monitoring, bin-packing, and consolidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, List, Optional, Set


class CpuOvercommitType(str, Enum):
  NONE = "CPU_OVERCOMMIT_TYPE_NONE"
  ENABLED = "CPU_OVERCOMMIT_TYPE_ENABLED"


class MaintenancePolicy(str, Enum):
  DEFAULT = "DEFAULT"  # Migrate within node group
  RESTART_IN_PLACE = "RESTART_IN_PLACE"
  MIGRATE_WITHIN_NODE_GROUP = "MIGRATE_WITHIN_NODE_GROUP"


class LicenseModel(str, Enum):
  """Microsoft / OS licensing model affecting physical serverId reassignment rules."""

  PER_USER_VDA = "PER_USER_VDA"  # Windows 10/11 Enterprise E3/E5 or VDA per-user (no 90-day host lock)
  PER_CORE_BYOL = "PER_CORE_BYOL"  # Windows Server / SQL Server BYOL (strict 90-day serverId rule)
  PAYG_OR_LINUX = "PAYG_OR_LINUX"  # No BYOL physical host lock


@dataclass
class VMInstance:
  """Represents a Compute Engine VM running on a Sole-Tenant Node."""

  name: str
  zone: str
  vcpus: int
  memory_mb: int
  node_name: str
  status: str = "RUNNING"
  min_node_cpus: Optional[int] = None
  os_family: str = "windows-11-x64-byol"
  license_model: LicenseModel = LicenseModel.PER_USER_VDA
  has_gpu: bool = False
  has_local_ssd: bool = False
  pinned_to_node: bool = False
  shielded_vtpm: bool = True
  active_vdi_sessions: int = 0
  labels: Dict[str, str] = field(default_factory=dict)

  @property
  def effective_min_cpus(self) -> int:
    """Minimum guaranteed physical vCPUs required when CPU overcommit is enabled."""
    return self.min_node_cpus if self.min_node_cpus is not None else self.vcpus

  @property
  def requires_live_migration(self) -> bool:
    """RUNNING VMs require live migration; TERMINATED/STOPPED VMs only need affinity reassignment."""
    return self.status == "RUNNING"

  def migration_blocker_reason(self) -> Optional[str]:
    """Returns a human-readable reason if this VM cannot be moved off its node, else None."""
    if self.status not in ("RUNNING", "TERMINATED", "STOPPED"):
      return f"VM is in transient state {self.status} (must be RUNNING or TERMINATED)"
    if self.has_gpu and self.requires_live_migration:
      return "RUNNING VM has attached GPU(s), which cannot be live-migrated"
    if self.has_local_ssd and self.requires_live_migration:
      return "RUNNING VM has attached Local SSD(s) blocking manual live migration"
    if self.pinned_to_node:
      return "VM is explicitly pinned to its physical host via label/policy"
    return None


@dataclass
class SoleTenantNode:
  """Represents a single physical Sole-Tenant Node inside a Node Group."""

  name: str
  node_group: str
  zone: str
  node_type: str
  server_id: str
  total_vcpus: int
  total_memory_mb: int
  status: str = "READY"
  cpu_overcommit_type: CpuOvercommitType = CpuOvercommitType.NONE
  max_overcommit_factor: float = 1.0  # Up to 2.0 when CPU_OVERCOMMIT_TYPE_ENABLED
  instances: List[VMInstance] = field(default_factory=list)
  hourly_cost_usd: float = 3.50  # Full-node billing rate regardless of VM count

  @property
  def used_nominal_vcpus(self) -> int:
    return sum(vm.vcpus for vm in self.instances)

  @property
  def used_min_physical_vcpus(self) -> int:
    return sum(vm.effective_min_cpus for vm in self.instances)

  @property
  def used_memory_mb(self) -> int:
    return sum(vm.memory_mb for vm in self.instances)

  @property
  def vcpu_utilization_ratio(self) -> float:
    if self.total_vcpus <= 0:
      return 0.0
    return self.used_nominal_vcpus / self.total_vcpus

  @property
  def memory_utilization_ratio(self) -> float:
    if self.total_memory_mb <= 0:
      return 0.0
    return self.used_memory_mb / self.total_memory_mb

  @property
  def dominant_utilization(self) -> float:
    return max(self.vcpu_utilization_ratio, self.memory_utilization_ratio)


@dataclass
class ServerLicenseHistory:
  """Tracks physical serverId assignments for Microsoft 90-day reassignment compliance."""

  license_pool_id: str
  assigned_server_ids: Dict[str, datetime] = field(default_factory=dict)

  def is_server_eligible(
      self,
      target_server_id: str,
      max_licensed_hosts: int,
      now: Optional[datetime] = None,
      reassignment_window_days: int = 90,
  ) -> bool:
    """Checks if moving a PER_CORE_BYOL workload to target_server_id violates the 90-day rule."""
    if now is None:
      now = datetime.now(timezone.utc)
    if target_server_id in self.assigned_server_ids:
      return True
    active_servers_in_window = [
        sid
        for sid, assigned_at in self.assigned_server_ids.items()
        if (now - assigned_at).days < reassignment_window_days
    ]
    return len(active_servers_in_window) < max_licensed_hosts


@dataclass
class MigrationMove:
  """A single planned VM move (live migration or stopped-VM affinity reassignment)."""

  vm_name: str
  zone: str
  source_node: str
  source_server_id: str
  target_node: str
  target_server_id: str
  vcpus: int
  memory_mb: int
  os_family: str
  license_model: LicenseModel
  move_type: str = "LIVE_MIGRATE"  # LIVE_MIGRATE | AFFINITY_REASSIGN


@dataclass
class NodeDrainPlan:
  """Plan to completely drain a single underutilized Sole-Tenant Node and delete it."""

  drained_node_name: str
  drained_server_id: str
  node_group: str
  zone: str
  moves: List[MigrationMove]
  estimated_hourly_savings_usd: float

  @property
  def estimated_monthly_savings_usd(self) -> float:
    return round(self.estimated_hourly_savings_usd * 730.0, 2)


@dataclass
class ConsolidationPlan:
  """Complete bin-packing optimization plan for a Sole-Tenant Node Group."""

  project_id: str
  zone: str
  node_group: str
  initial_node_count: int
  theoretical_min_nodes: int
  target_node_count: int
  drain_plans: List[NodeDrainPlan] = field(default_factory=list)
  skipped_nodes_reasons: Dict[str, str] = field(default_factory=dict)

  @property
  def nodes_to_relinquish_count(self) -> int:
    return len(self.drain_plans)

  @property
  def total_migrations_count(self) -> int:
    return sum(len(dp.moves) for dp in self.drain_plans)

  @property
  def total_monthly_savings_usd(self) -> float:
    return round(sum(dp.estimated_monthly_savings_usd for dp in self.drain_plans), 2)
