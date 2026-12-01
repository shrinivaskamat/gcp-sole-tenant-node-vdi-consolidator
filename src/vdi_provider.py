"""Pluggable VDI Provider adapters (Citrix DaaS, Omnissa Horizon, Leostream, None).

Allows `stn-consolidator` to:
1. Query active VDI user sessions before live-migrating Windows 10/11 VMs.
2. Put VMs on a draining Sole-Tenant Node into broker Maintenance Mode so new user
   logins are not routed to a node being emptied.
3. Restore Maintenance Mode = False once the VM lands on the consolidated target node.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
import json
import logging
import os
from typing import Dict, List, Optional
import urllib.request

logger = logging.getLogger(__name__)


@dataclass
class VdiSessionState:
  """Represents a VM's VDI broker state."""

  vm_name: str
  active_sessions: int = 0
  in_maintenance_mode: bool = False


class VdiProviderAdapter(abc.ABC):
  """Interface for integrating Sole-Tenant Node consolidation with VDI brokers."""

  provider_name: str = "none"

  @abc.abstractmethod
  def get_machine_sessions(
      self, vm_names: List[str]
  ) -> Dict[str, VdiSessionState]:
    """Returns active session count and maintenance state keyed by VM name."""

  @abc.abstractmethod
  def set_maintenance_mode(self, vm_name: str, enabled: bool) -> bool:
    """Enables or disables VDI broker maintenance mode for `vm_name`."""


class NoOpVdiProvider(VdiProviderAdapter):
  """Default adapter when no VDI broker integration is configured (`vdi_provider=none`)."""

  provider_name = "none"

  def get_machine_sessions(
      self, vm_names: List[str]
  ) -> Dict[str, VdiSessionState]:
    return {name: VdiSessionState(vm_name=name) for name in vm_names}

  def set_maintenance_mode(self, vm_name: str, enabled: bool) -> bool:
    return True


class SimulatedVdiProvider(VdiProviderAdapter):
  """In-memory VDI broker simulator for testing session-aware consolidation."""

  provider_name = "simulated"

  def __init__(
      self, initial_states: Optional[Dict[str, VdiSessionState]] = None
  ) -> None:
    self.states: Dict[str, VdiSessionState] = initial_states or {}
    self.maintenance_history: List[tuple[str, bool]] = []

  def get_machine_sessions(
      self, vm_names: List[str]
  ) -> Dict[str, VdiSessionState]:
    return {
        name: self.states.get(name, VdiSessionState(vm_name=name))
        for name in vm_names
    }

  def set_maintenance_mode(self, vm_name: str, enabled: bool) -> bool:
    state = self.states.setdefault(vm_name, VdiSessionState(vm_name=vm_name))
    state.in_maintenance_mode = enabled
    self.maintenance_history.append((vm_name, enabled))
    return True


class _RestVdiProvider(VdiProviderAdapter):
  """Base REST helper for external VDI broker APIs using standard-library urllib."""

  def __init__(
      self,
      api_url: str,
      bearer_token: str,
      extra_headers: Optional[Dict[str, str]] = None,
      timeout_sec: int = 10,
  ) -> None:
    self.api_url = api_url.rstrip("/")
    self.bearer_token = bearer_token
    self.extra_headers = extra_headers or {}
    self.timeout_sec = timeout_sec

  def _request_json(
      self, method: str, path: str, payload: Optional[Dict] = None
  ) -> Dict:
    headers = {
        "Authorization": f"Bearer {self.bearer_token}",
        "Content-Type": "application/json",
        **self.extra_headers,
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{self.api_url}{path}", data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
      raw = resp.read().decode("utf-8")
      return json.loads(raw) if raw else {}


class CitrixDaaSProvider(_RestVdiProvider):
  """Citrix DaaS / CVAD REST API integration (`vdi_provider=citrix`)."""

  provider_name = "citrix"

  def __init__(
      self,
      api_url: Optional[str] = None,
      bearer_token: Optional[str] = None,
      customer_id: Optional[str] = None,
  ) -> None:
    url = api_url or os.environ.get("VDI_API_URL", "https://api-us.cloud.com")
    token = bearer_token or os.environ.get("VDI_API_TOKEN", "")
    cust = customer_id or os.environ.get("CITRIX_CUSTOMER_ID", "")
    super().__init__(
        api_url=url,
        bearer_token=token,
        extra_headers={"Citrix-CustomerId": cust} if cust else {},
    )

  def get_machine_sessions(
      self, vm_names: List[str]
  ) -> Dict[str, VdiSessionState]:
    result = {name: VdiSessionState(vm_name=name) for name in vm_names}
    if not self.bearer_token:
      return result
    try:
      data = self._request_json("GET", "/cvad/manage/Machines")
      for item in data.get("Items", []):
        name = item.get("HostedMachineName") or item.get("Name", "").split("\\")[-1]
        if name in result:
          result[name] = VdiSessionState(
              vm_name=name,
              active_sessions=int(item.get("SessionCount", 0)),
              in_maintenance_mode=bool(item.get("InMaintenanceMode", False)),
          )
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning("Citrix DaaS session lookup failed (non-fatal): %s", exc)
    return result

  def set_maintenance_mode(self, vm_name: str, enabled: bool) -> bool:
    if not self.bearer_token:
      return True
    try:
      self._request_json(
          "PATCH",
          f"/cvad/manage/Machines/{vm_name}",
          {"InMaintenanceMode": enabled},
      )
      return True
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning(
          "Citrix DaaS maintenance mode update failed for %s: %s", vm_name, exc
      )
      return False


class HorizonVdiProvider(_RestVdiProvider):
  """Omnissa Horizon REST API integration (`vdi_provider=horizon`)."""

  provider_name = "horizon"

  def __init__(
      self,
      api_url: Optional[str] = None,
      bearer_token: Optional[str] = None,
  ) -> None:
    url = api_url or os.environ.get("VDI_API_URL", "")
    token = bearer_token or os.environ.get("VDI_API_TOKEN", "")
    super().__init__(api_url=url, bearer_token=token)

  def get_machine_sessions(
      self, vm_names: List[str]
  ) -> Dict[str, VdiSessionState]:
    result = {name: VdiSessionState(vm_name=name) for name in vm_names}
    if not self.api_url or not self.bearer_token:
      return result
    try:
      sessions = self._request_json("GET", "/rest/monitor/v1/sessions")
      counts: Dict[str, int] = {}
      for sess in sessions if isinstance(sessions, list) else []:
        m_name = sess.get("machine_name", "")
        if sess.get("session_state") == "CONNECTED":
          counts[m_name] = counts.get(m_name, 0) + 1
      for name in result:
        result[name].active_sessions = counts.get(name, 0)
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning("Horizon session lookup failed (non-fatal): %s", exc)
    return result

  def set_maintenance_mode(self, vm_name: str, enabled: bool) -> bool:
    if not self.api_url or not self.bearer_token:
      return True
    action = "enter-maintenance" if enabled else "exit-maintenance"
    try:
      self._request_json(
          "POST",
          f"/rest/inventory/v1/machines/action/{action}",
          {"machine_names": [vm_name]},
      )
      return True
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning(
          "Horizon maintenance mode (%s) failed for %s: %s", action, vm_name, exc
      )
      return False


class LeostreamVdiProvider(_RestVdiProvider):
  """Leostream Connection Broker REST API integration (`vdi_provider=leostream`)."""

  provider_name = "leostream"

  def __init__(
      self,
      api_url: Optional[str] = None,
      bearer_token: Optional[str] = None,
  ) -> None:
    url = api_url or os.environ.get("VDI_API_URL", "")
    token = bearer_token or os.environ.get("VDI_API_TOKEN", "")
    super().__init__(api_url=url, bearer_token=token)

  def get_machine_sessions(
      self, vm_names: List[str]
  ) -> Dict[str, VdiSessionState]:
    result = {name: VdiSessionState(vm_name=name) for name in vm_names}
    if not self.api_url or not self.bearer_token:
      return result
    try:
      data = self._request_json("GET", "/rest/v1/sessions")
      for sess in data.get("sessions", []):
        m_name = sess.get("desktop_name", "")
        if m_name in result:
          result[m_name].active_sessions += 1
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning("Leostream session lookup failed (non-fatal): %s", exc)
    return result

  def set_maintenance_mode(self, vm_name: str, enabled: bool) -> bool:
    if not self.api_url or not self.bearer_token:
      return True
    try:
      self._request_json(
          "PUT",
          f"/rest/v1/desktops/{vm_name}",
          {"available": 0 if enabled else 1},
      )
      return True
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning(
          "Leostream availability update failed for %s: %s", vm_name, exc
      )
      return False


def create_vdi_provider(provider_name: str) -> VdiProviderAdapter:
  """Factory returning the configured VDI provider adapter."""
  normalized = (provider_name or "none").strip().lower()
  if normalized == "citrix":
    return CitrixDaaSProvider()
  if normalized == "horizon":
    return HorizonVdiProvider()
  if normalized == "leostream":
    return LeostreamVdiProvider()
  return NoOpVdiProvider()
