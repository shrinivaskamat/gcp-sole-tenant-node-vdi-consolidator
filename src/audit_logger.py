"""BigQuery FinOps and Microsoft 90-day physical serverId audit logger."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class BigQueryAuditLogger:
  """Logs Sole-Tenant Node VM migrations and node deletions to BigQuery."""

  def __init__(
      self,
      project_id: str,
      dataset_id: str = "stn_finops_audit",
      table_id: str = "consolidation_events",
      enabled: bool = True,
  ) -> None:
    self.project_id = project_id
    self.dataset_id = dataset_id
    self.table_id = table_id
    self.enabled = enabled
    self._client: Optional[Any] = None

  @property
  def full_table_id(self) -> str:
    return f"{self.project_id}.{self.dataset_id}.{self.table_id}"

  def _ensure_table(self) -> Any:
    from google.cloud import bigquery  # type: ignore

    if self._client is None:
      self._client = bigquery.Client(project=self.project_id)

    schema = [
        bigquery.SchemaField("event_timestamp", "TIMESTAMP", mode="REQUIRED"),
        bigquery.SchemaField("event_type", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("project_id", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("zone", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("node_group", "STRING", mode="REQUIRED"),
        bigquery.SchemaField("vm_name", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("move_type", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("os_family", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("source_node", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("source_server_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("target_node", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("target_server_id", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("relinquished_node", "STRING", mode="NULLABLE"),
        bigquery.SchemaField("estimated_monthly_savings_usd", "FLOAT64", mode="NULLABLE"),
    ]
    table = bigquery.Table(self.full_table_id, schema=schema)
    self._client.create_table(table, exists_ok=True)
    return self._client

  def build_audit_rows(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      executed_migrations: List[Dict[str, str]],
      relinquished_nodes: List[str],
      estimated_monthly_savings_usd: float,
      now: Optional[datetime] = None,
  ) -> List[Dict[str, Any]]:
    if now is None:
      now = datetime.now(timezone.utc)
    ts = now.isoformat()
    rows: List[Dict[str, Any]] = []

    for m in executed_migrations:
      rows.append({
          "event_timestamp": ts,
          "event_type": "VM_MOVE",
          "project_id": project_id,
          "zone": zone,
          "node_group": node_group,
          "vm_name": m.get("vm_name"),
          "move_type": m.get("move_type", "LIVE_MIGRATE"),
          "os_family": m.get("os_family"),
          "source_node": m.get("from_node"),
          "source_server_id": m.get("from_server_id"),
          "target_node": m.get("to_node"),
          "target_server_id": m.get("to_server_id"),
          "relinquished_node": None,
          "estimated_monthly_savings_usd": 0.0,
      })

    per_node_savings = (
        round(estimated_monthly_savings_usd / len(relinquished_nodes), 2)
        if relinquished_nodes
        else 0.0
    )
    for node_name in relinquished_nodes:
      rows.append({
          "event_timestamp": ts,
          "event_type": "NODE_RELINQUISHED",
          "project_id": project_id,
          "zone": zone,
          "node_group": node_group,
          "vm_name": None,
          "move_type": None,
          "os_family": None,
          "source_node": node_name,
          "source_server_id": None,
          "target_node": None,
          "target_server_id": None,
          "relinquished_node": node_name,
          "estimated_monthly_savings_usd": per_node_savings,
      })

    return rows

  def log_consolidation_events(
      self,
      project_id: str,
      zone: str,
      node_group: str,
      executed_migrations: List[Dict[str, str]],
      relinquished_nodes: List[str],
      estimated_monthly_savings_usd: float,
      now: Optional[datetime] = None,
  ) -> int:
    """Writes audit rows to BigQuery. Returns number of rows inserted."""
    if not self.enabled or (not executed_migrations and not relinquished_nodes):
      return 0

    rows = self.build_audit_rows(
        project_id=project_id,
        zone=zone,
        node_group=node_group,
        executed_migrations=executed_migrations,
        relinquished_nodes=relinquished_nodes,
        estimated_monthly_savings_usd=estimated_monthly_savings_usd,
        now=now,
    )
    try:
      client = self._ensure_table()
      errors = client.insert_rows_json(self.full_table_id, rows)
      if errors:
        logger.error("BigQuery insert_rows_json errors: %s", errors)
        return 0
      logger.info("Logged %d consolidation audit row(s) to %s", len(rows), self.full_table_id)
      return len(rows)
    except Exception as exc:  # pylint: disable=broad-except
      logger.warning("Failed to write BigQuery audit log (non-fatal): %s", exc)
      return 0
