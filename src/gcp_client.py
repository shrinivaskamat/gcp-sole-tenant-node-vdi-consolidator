"""Google Cloud Compute Engine API client and stateful simulator for Sole-Tenant Nodes."""

from __future__ import annotations

import abc
import logging
import time
from typing import Dict, List, Optional

from src.models import (
    CpuOvercommitType,
    LicenseModel,
    SoleTenantNode,
    VMInstance,
)

logger = logging.getLogger(__name__)


class ComputeEngineAdapter(abc.ABC):
  """Interface for Sole-Tenant Node and VM operations on Google Cloud Compute Engine."""

  @abc.abstractmethod
  def list_sole_tenant_nodes(
      self, project_id: str, zone: str, node_group: str
  ) -> List[SoleTenantNode]:
    """Lists all physical nodes and their resident VMs in a Sole-Tenant Node Group."""

  @abc.abstractmethod
  def live_migrate_vm_to_node(
      self,
      project_id: str,
      zone: str,
      vm_name: str,
      target_node_name: str,
  ) -> bool:
    """Triggers a manual live migration of `vm_name` to `target_node_name` and waits for DONE."""

  @abc.abstractmethod
  def relax_vm_affinity_to_node_group(
      self,
      project_id: str,
      zone: str,
      vm_name: str,
      node_group: str,
  ) -> bool:
    """Resets VM node affinity from specific node-name back to node-group-name after drain."""

  @abc.abstractmethod
  def delete_empty_node(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      node_name: str,
  ) -> bool:
    """Relinquishes/deletes an empty sole-tenant node via `nodeGroups.deleteNodes`."""


class GcpComputeEngineClient(ComputeEngineAdapter):
  """Production Compute Engine v1 API client using `google-cloud-compute`."""

  # Known Node Type physical specifications fallback map (vCPUs, Memory MB, Est. Hourly USD)
  NODE_TYPE_SPECS = {
      "n2-node-80-640": (80, 640 * 1024, 3.82),
      "c2-node-60-240": (60, 240 * 1024, 3.10),
      "n1-node-96-624": (96, 624 * 1024, 4.56),
      "c3-node-176-1408": (176, 1408 * 1024, 8.95),
      "m2-node-208-6016": (208, 6016 * 1024, 38.50),
  }

  def __init__(self, operation_timeout_sec: int = 300) -> None:
    self.operation_timeout_sec = operation_timeout_sec
    # Lazy import google-cloud-compute so local tests/simulations work without GCP credentials
    from google.cloud import compute_v1  # type: ignore

    self._compute_v1 = compute_v1
    self._node_groups_client = compute_v1.NodeGroupsClient()
    self._node_types_client = compute_v1.NodeTypesClient()
    self._instances_client = compute_v1.InstancesClient()
    self._machine_types_client = compute_v1.MachineTypesClient()
    self._zone_ops_client = compute_v1.ZoneOperationsClient()

  def _resolve_node_type_capacity(
      self, project_id: str, zone: str, node_type_name: str
  ) -> tuple[int, int, float]:
    short_name = node_type_name.split("/")[-1]
    if short_name in self.NODE_TYPE_SPECS:
      return self.NODE_TYPE_SPECS[short_name]
    nt = self._node_types_client.get(
        project=project_id, zone=zone, node_type=short_name
    )
    # Estimate hourly rate at ~$0.048 per physical vCPU if not in static table
    return int(nt.guest_cpus), int(nt.memory_mb), round(int(nt.guest_cpus) * 0.048, 2)

  def _inspect_vm(
      self, project_id: str, zone: str, vm_url: str, current_node_name: str
  ) -> VMInstance:
    vm_name = vm_url.split("/")[-1]
    inst = self._instances_client.get(
        project=project_id, zone=zone, instance=vm_name
    )
    mt_name = inst.machine_type.split("/")[-1]
    mt = self._machine_types_client.get(
        project=project_id, zone=zone, machine_type=mt_name
    )
    labels = dict(inst.labels) if inst.labels else {}
    os_family = labels.get("os-family", "windows-11-x64-byol")
    license_str = labels.get("license-model", "PER_USER_VDA").upper()
    license_model = (
        LicenseModel[license_str]
        if license_str in LicenseModel.__members__
        else LicenseModel.PER_USER_VDA
    )

    has_gpu = bool(inst.guest_accelerators and len(inst.guest_accelerators) > 0)
    has_local_ssd = any(
        getattr(d, "type_", "") == "SCRATCH" for d in (inst.disks or [])
    )
    min_node_cpus = (
        int(inst.scheduling.min_node_cpus)
        if inst.scheduling and inst.scheduling.min_node_cpus
        else None
    )
    shielded_vtpm = (
        bool(inst.shielded_instance_config.enable_vtpm)
        if inst.shielded_instance_config
        else False
    )

    return VMInstance(
        name=vm_name,
        zone=zone,
        vcpus=int(mt.guest_cpus),
        memory_mb=int(mt.memory_mb),
        node_name=current_node_name,
        status=str(inst.status),
        min_node_cpus=min_node_cpus,
        os_family=os_family,
        license_model=license_model,
        has_gpu=has_gpu,
        has_local_ssd=has_local_ssd,
        pinned_to_node=labels.get("pin-to-node", "false").lower() == "true",
        shielded_vtpm=shielded_vtpm,
        labels=labels,
    )

  def list_sole_tenant_nodes(
      self, project_id: str, zone: str, node_group: str
  ) -> List[SoleTenantNode]:
    nodes_pager = self._node_groups_client.list_nodes(
        project=project_id, zone=zone, node_group=node_group
    )
    result: List[SoleTenantNode] = []
    for raw_node in nodes_pager:
      total_vcpus, total_mem_mb, hourly_cost = self._resolve_node_type_capacity(
          project_id, zone, raw_node.node_type
      )
      overcommit = (
          CpuOvercommitType.ENABLED
          if str(raw_node.cpu_overcommit_type) == "CPU_OVERCOMMIT_TYPE_ENABLED"
          else CpuOvercommitType.NONE
      )
      vms = [
          self._inspect_vm(project_id, zone, vm_url, raw_node.name)
          for vm_url in (raw_node.instances or [])
      ]
      result.append(
          SoleTenantNode(
              name=raw_node.name,
              node_group=node_group,
              zone=zone,
              node_type=raw_node.node_type.split("/")[-1],
              server_id=raw_node.server_id or f"server-{raw_node.name}",
              total_vcpus=total_vcpus,
              total_memory_mb=total_mem_mb,
              status=str(raw_node.status),
              cpu_overcommit_type=overcommit,
              max_overcommit_factor=(
                  2.0 if overcommit == CpuOvercommitType.ENABLED else 1.0
              ),
              instances=vms,
              hourly_cost_usd=hourly_cost,
          )
      )
    return result

  def live_migrate_vm_to_node(
      self,
      project_id: str,
      zone: str,
      vm_name: str,
      target_node_name: str,
  ) -> bool:
    """Updates VM scheduling.nodeAffinities to target `target_node_name`, triggering live migration."""
    inst = self._instances_client.get(
        project=project_id, zone=zone, instance=vm_name
    )
    affinity = self._compute_v1.SchedulingNodeAffinity(
        key="compute.googleapis.com/node-name",
        operator="IN",
        values=[target_node_name],
    )
    inst.scheduling.node_affinities = [affinity]

    logger.info(
        "Triggering live migration of VM %s to sole-tenant node %s in zone %s",
        vm_name,
        target_node_name,
        zone,
    )
    op = self._instances_client.update(
        project=project_id,
        zone=zone,
        instance=vm_name,
        instance_resource=inst,
    )
    completed_op = self._zone_ops_client.wait(
        project=project_id,
        zone=zone,
        operation=op.name,
        timeout=self.operation_timeout_sec,
    )
    if completed_op.error and completed_op.error.errors:
      logger.error(
          "Live migration of VM %s failed: %s", vm_name, completed_op.error
      )
      return False
    return True

  def relax_vm_affinity_to_node_group(
      self,
      project_id: str,
      zone: str,
      vm_name: str,
      node_group: str,
  ) -> bool:
    """Restores VM affinity to `compute.googleapis.com/node-group-name` after old node is deleted."""
    inst = self._instances_client.get(
        project=project_id, zone=zone, instance=vm_name
    )
    affinity = self._compute_v1.SchedulingNodeAffinity(
        key="compute.googleapis.com/node-group-name",
        operator="IN",
        values=[node_group],
    )
    inst.scheduling.node_affinities = [affinity]
    op = self._instances_client.update(
        project=project_id,
        zone=zone,
        instance=vm_name,
        instance_resource=inst,
    )
    self._zone_ops_client.wait(
        project=project_id,
        zone=zone,
        operation=op.name,
        timeout=self.operation_timeout_sec,
    )
    return True

  def delete_empty_node(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      node_name: str,
  ) -> bool:
    """Deletes a specific empty node from the node group via `nodeGroups.deleteNodes`."""
    # Safety check: re-fetch node list right before deletion to guarantee 0 VMs on node_name
    current_nodes = self.list_sole_tenant_nodes(project_id, zone, node_group)
    target = next((n for n in current_nodes if n.name == node_name), None)
    if target is None:
      logger.warning("Node %s already absent from node group %s", node_name, node_group)
      return True
    if len(target.instances) > 0:
      raise RuntimeError(
          f"SAFETY ABORT: Refusing to delete node {node_name} because it still hosts "
          f"{len(target.instances)} VM(s): {[v.name for v in target.instances]}"
      )

    req = self._compute_v1.NodeGroupsDeleteNodesRequest(nodes=[node_name])
    op = self._node_groups_client.delete_nodes(
        project=project_id,
        zone=zone,
        node_group=node_group,
        node_groups_delete_nodes_request_resource=req,
    )
    completed_op = self._zone_ops_client.wait(
        project=project_id,
        zone=zone,
        operation=op.name,
        timeout=self.operation_timeout_sec,
    )
    if completed_op.error and completed_op.error.errors:
      logger.error("Failed to delete empty node %s: %s", node_name, completed_op.error)
      return False
    return True


class InMemorySimulatedComputeClient(ComputeEngineAdapter):
  """Stateful in-memory Compute Engine simulator for local testing and dry-run demos."""

  def __init__(self, nodes: List[SoleTenantNode]) -> None:
    self._nodes: Dict[str, SoleTenantNode] = {n.name: n for n in nodes}
    self.migration_audit_log: List[Dict[str, str]] = []
    self.deleted_nodes_log: List[str] = []

  def list_sole_tenant_nodes(
      self, project_id: str, zone: str, node_group: str
  ) -> List[SoleTenantNode]:
    return [
        n
        for n in self._nodes.values()
        if n.zone == zone and n.node_group == node_group
    ]

  def live_migrate_vm_to_node(
      self,
      project_id: str,
      zone: str,
      vm_name: str,
      target_node_name: str,
  ) -> bool:
    if target_node_name not in self._nodes:
      return False
    source_node: Optional[SoleTenantNode] = None
    vm_obj: Optional[VMInstance] = None
    for node in self._nodes.values():
      for vm in node.instances:
        if vm.name == vm_name:
          source_node = node
          vm_obj = vm
          break
      if vm_obj:
        break

    if source_node is None or vm_obj is None:
      return False

    target_node = self._nodes[target_node_name]
    source_node.instances = [
        v for v in source_node.instances if v.name != vm_name
    ]
    vm_obj.node_name = target_node_name
    target_node.instances.append(vm_obj)

    self.migration_audit_log.append({
        "vm_name": vm_name,
        "from_node": source_node.name,
        "from_server_id": source_node.server_id,
        "to_node": target_node.name,
        "to_server_id": target_node.server_id,
        "os_family": vm_obj.os_family,
    })
    return True

  def relax_vm_affinity_to_node_group(
      self,
      project_id: str,
      zone: str,
      vm_name: str,
      node_group: str,
  ) -> bool:
    return True

  def delete_empty_node(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      node_name: str,
  ) -> bool:
    node = self._nodes.get(node_name)
    if node is None:
      return False
    if len(node.instances) > 0:
      raise RuntimeError(
          f"SAFETY ABORT: Cannot delete non-empty sole-tenant node {node_name}; "
          f"remaining VMs: {[v.name for v in node.instances]}"
      )
    del self._nodes[node_name]
    self.deleted_nodes_log.append(node_name)
    return True
