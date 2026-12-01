# Google Cloud Sole-Tenant Node (STN) Consolidator & VDI Cost Optimizer

Automates **continuous monitoring**, **multi-dimensional capacity verification**, **Best-Fit Decreasing (BFD) VM live migration**, and **immediate physical node relinquishment (`nodeGroups.deleteNodes`)** for Google Cloud Sole-Tenant Nodes running **Windows 10 / Windows 11 BYOL** and **Windows Server** workloads.

---

## 1. What Problem Are We Solving?

### The Sole-Tenant Node Billing Trap
In Google Cloud Compute Engine, **Sole-Tenant Nodes (STNs)** provide dedicated physical host servers—which is **mandatory** under Microsoft Product Terms for **Windows 10 / Windows 11 BYOL** (VDA / Enterprise E3/E5) and **Windows Server BYOL** workloads.

However, Sole-Tenant Nodes come with a major FinOps challenge:
1. **100% Full-Host Billing**: Google Cloud bills you for **100% of a physical node's vCPUs and memory** (plus the sole-tenancy premium) from provisioning until deletion—**even if only 1 small VM is running on that physical host**.
2. **Native Autoscaler Gap**: Compute Engine's native Node Group Autoscaler (`--autoscaler-mode=on`) can scale in and delete nodes, **but it only deletes nodes that are already 100% empty (`0` VMs)**. It never proactively live-migrates VMs off sparsely populated nodes to pack them into fewer physical servers.
3. **Manual Drain Risk**: Manually moving VMs without verifying memory (never overcommitted), CPU overcommit (`minNodeCpus`), and Microsoft's **90-day physical `serverId` reassignment rule** risks failed migrations, downtime, or Microsoft licensing non-compliance.

### What This Controller Does
1. **Continuous & Event-Driven Monitoring**: Runs periodically via **Cloud Scheduler** (`*/15 * * * *`) and reactively via **Eventarc** whenever VMs are **stopped** (`v1.compute.instances.stop`) or **deleted** (`v1.compute.instances.delete`).
2. **Capacity-Verified Best-Fit Decreasing (BFD)**: Simulates draining the least-loaded node onto remaining nodes while strictly verifying:
   - **Memory** (never overcommitted) within safety headroom (`--mem-cap`, default `0.85`)
   - **vCPUs** (supporting both `CPU_OVERCOMMIT_TYPE_NONE` and `CPU_OVERCOMMIT_TYPE_ENABLED` up to 2.0x with `minNodeCpus`)
   - **All-or-Nothing Drain Rule**: Only moves VMs off a node if **100% of its VMs** fit elsewhere (moving 3 of 4 VMs and leaving 1 behind saves **\$0**).
   - **Microsoft 90-Day `serverId` Rule**: Enforces 90-day physical host lock-in for `PER_CORE_BYOL` workloads while allowing dynamic consolidation for `PER_USER_VDA` (Windows 10/11 VDI).
3. **Zero-Downtime Live Migration + Stopped VM Reassignment**:
   - `RUNNING` VMs are **live-migrated** (`LIVE_MIGRATE`) with zero downtime.
   - `TERMINATED` (stopped) VMs are reassigned via metadata (`AFFINITY_REASSIGN`) so powered-off VDI desktops never block draining an underutilized physical node.
4. **Immediate Node Relinquishment**: Verifies `0` VMs remain on the drained node and immediately calls `nodeGroups.deleteNodes` to stop 100% of that node's billing.
5. **FinOps & License Audit Trail**: Logs every `source_server_id` $\rightarrow$ `target_server_id` transition and relinquished node to **BigQuery** (`stn_finops_audit.consolidation_events`).

---

## 2. How This Helps VDI Vendors & Customers

VDI control planes (**Citrix DaaS / CVAD**, **Omnissa Horizon**, **Leostream**, **Workspot**, **Parallels RAS**) already manage **user sessions** and **VM power states** (powering off or deleting idle Windows 10/11 desktops after hours). However, without STN consolidation, powering off 50% of VMs across 10 Sole-Tenant Nodes often leaves 1–2 VMs stranded on every node—**resulting in 0% infrastructure savings on GCP**.

By pairing VDI power management with `stn-consolidator`, VDI vendors unlock **two-stage cost optimization**:

```
  [VDI Broker: Citrix / Horizon / Leostream]
    1. Logs off idle/disconnected Windows 10/11 users
    2. Powers off or deletes idle VMs (instances.stop / instances.delete)
                      │
                      ▼ (Eventarc / Webhook)
  [stn-consolidator on Cloud Run]
    3. Queries VDI broker for active user sessions (skip_active_sessions option)
    4. Sets VDI Maintenance Mode = ON for VMs on the draining node
    5. Live-migrates active VMs & reassigns stopped VMs onto fewer nodes
    6. Calls nodeGroups.deleteNodes -> stops 100% of full-host billing
```

### Pluggable `vdi_provider` Support
Configure VDI broker integration via Terraform (`vdi_provider`), environment variable (`VDI_PROVIDER`), CLI (`--vdi-provider`), or per-request JSON payload:
- **`none`** (default): Passive integration via GCP Cloud Audit Logs (`instances.stop` / `instances.delete`). Works out-of-the-box with **any** VDI vendor.
- **`citrix`**: Queries Citrix DaaS (`/cvad/manage/Machines`) for `SessionCount` and toggles `InMaintenanceMode` during node drains.
- **`horizon`**: Queries Omnissa Horizon (`/rest/monitor/v1/sessions`) and toggles `enter-maintenance` / `exit-maintenance` during node drains.
- **`leostream`**: Queries Leostream (`/rest/v1/sessions`) and toggles desktop availability during node drains.

---

## 3. Architecture & Project Structure

- [`Skills.md`](./Skills.md) — Deep-dive reference on GCP Sole-Tenant Nodes, Live Migration, Windows 10/11 BYOL licensing & technical rules, and bin-packing math.
- [`src/models.py`](./src/models.py) — Domain models (`SoleTenantNode`, `VMInstance`, `LicenseModel`, `ConsolidationPlan`, `ServerLicenseHistory`).
- [`src/bin_packer.py`](./src/bin_packer.py) — Multi-dimensional **Best-Fit Decreasing (BFD)** solver & capacity verifier.
- [`src/vdi_provider.py`](./src/vdi_provider.py) — Pluggable VDI broker adapters (`citrix`, `horizon`, `leostream`, `none`, `simulated`).
- [`src/gcp_client.py`](./src/gcp_client.py) — Production `GcpComputeEngineClient` (`google-cloud-compute`) + `InMemorySimulatedComputeClient`.
- [`src/controller.py`](./src/controller.py) — `SoleTenantConsolidationController` orchestrating VDI session checks, maintenance mode sync, live migrations, empty-node verification, and `deleteNodes`.
- [`src/audit_logger.py`](./src/audit_logger.py) — BigQuery FinOps & Microsoft 90-day `serverId` audit logger.
- [`src/main.py`](./src/main.py) — Cloud Run HTTP entrypoint & CLI runner.
- [`tests/test_consolidator.py`](./tests/test_consolidator.py) — 9 unit & integration tests.
- [`terraform/`](./terraform/) — Terraform IaC for least-privilege custom IAM role, Cloud Run v2, Cloud Scheduler, Eventarc (`instances.delete` + `instances.stop`), and BigQuery dataset.

---

## 4. Quick Start (Local Simulation & Tests)

### 1. Run the Unit & Integration Test Suite (9/9 Tests)
```bash
PYTHONPATH=. python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. Run the 4-Node Windows 10/11 VDI Fleet Simulation
Simulates a 4-node `n2-node-80-640` Sole-Tenant Node Group (`$3.82/hr` per node) with 7 Windows 10/11 VMs spread across 4 nodes, packing them into 2 nodes and relinquishing `stn-win-node-4` and `stn-win-node-3` (saving **\$5,577.20/month**):
```bash
PYTHONPATH=. python3 -m src.main --simulate --vdi-provider=citrix
```
Add `--dry-run` to inspect the plan without executing moves:
```bash
PYTHONPATH=. python3 -m src.main --simulate --dry-run
```

---

## 5. Deploying to Google Cloud with Terraform

```bash
# 1. Build and push container image to Artifact Registry
gcloud builds submit --tag us-central1-docker.pkg.dev/YOUR_PROJECT/stn-repo/stn-consolidator:v3

# 2. Deploy Cloud Run + Eventarc + Cloud Scheduler + Custom Least-Privilege IAM Role + BigQuery
cd terraform
terraform init
terraform apply \
  -var="project_id=YOUR_PROJECT" \
  -var="zone=us-central1-a" \
  -var="node_group_name=win11-vdi-stn-group" \
  -var="vdi_provider=citrix" \
  -var="skip_active_sessions=true" \
  -var="container_image=us-central1-docker.pkg.dev/YOUR_PROJECT/stn-repo/stn-consolidator:v3"
```
