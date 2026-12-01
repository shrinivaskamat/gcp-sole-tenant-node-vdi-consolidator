---
name: sole-tenant-node-optimizer
description: >-
  Manages, monitors, and optimizes Google Cloud Sole-Tenant Nodes (STNs), live migration,
  and Windows 10/11 BYOL workloads. Use when designing or operating continuous VM
  bin-packing and node consolidation systems, verifying node resource capacity before
  live-migrating VMs, shrinking or relinquishing underutilized sole-tenant nodes to
  reduce full-node billing costs, or handling Windows 10/11 licensing and technical
  constraints on Compute Engine sole-tenant hardware.
---

# Google Cloud Sole-Tenant Node (STN) Consolidation, Live Migration & Windows 10/11 Skill

## 1. Why This Exists: The Sole-Tenant Node Billing Problem

In Google Cloud Compute Engine, **Sole-Tenant Nodes (STNs)** provide exclusive access to a physical server (host).
- **Full-Host Billing**: A customer pays for **100% of the physical node's vCPUs and memory** (plus a sole-tenancy premium, typically 10%, reduced by Committed Use Discounts) from the moment the node is provisioned until it is deleted/relinquished—**even if only 1 small VM is running on it**.
- **Built-in Autoscaler Limitation**: Compute Engine's native Node Group Autoscaler (`--autoscaler-mode=on`) can scale in (remove nodes), **but it only deletes nodes that are already 100% empty (0 VMs)**. It does **not** proactively live-migrate VMs off a sparsely populated node to consolidate them onto fewer nodes.
- **Our Goal**: Continuously monitor VM placement and resource utilization across sole-tenant nodes, safely bin-pack VMs from underutilized nodes onto remaining nodes with verified spare capacity via **Manual Live Migration**, and **relinquish/delete the drained node** so billing stops immediately.

---

## 2. Sole-Tenant Node Architecture & Resource Rules

### Hierarchy
1. **Node Type** (e.g., `c2-node-60-240`, `n2-node-80-640`, `m2-node-208-6016`, `c3-node-176-1408`): Defines the total physical vCPUs, memory (GB), and local SSD of a single dedicated host.
2. **Node Template**: Regional resource defining the Node Type, node affinity labels, CPU overcommit configuration, and GPU/local SSD settings.
3. **Node Group**: Zonal resource of homogeneous physical nodes created from a Node Template.
4. **Sole-Tenant Node**: Individual physical server (`node-name`) inside a Node Group, with a unique physical `serverId`.

### Capacity & Placement Rules (Must Verify Before Moving VMs)
Before migrating a VM of size $(vCPU_{vm}, MEM_{vm})$ from source node $N_s$ to target node $N_t$, verify all of the following on $N_t$:
1. **Memory (Never Overcommitted)**:
   $$\text{UsedMemory}(N_t) + MEM_{vm} \le \text{TotalMemory}(N_t) \times (1 - \text{SafetyBuffer}_{mem})$$
2. **vCPU (Supports Optional CPU Overcommit)**:
   - If CPU overcommit is `NONE`:
     $$\text{UsedvCPU}(N_t) + vCPU_{vm} \le \text{TotalvCPU}(N_t) \times (1 - \text{SafetyBuffer}_{cpu})$$
   - If CPU overcommit is `ENABLED` (up to 2.0x on supported machine types; requires `e2`, `n1`, `n2`, `n2d`, `c2d` etc. where supported):
     - Each VM defines `minNodeCpus` (minimum guaranteed physical vCPUs) and nominal `vCPUs`.
     - Sum of `minNodeCpus` on $N_t$ must not exceed $\text{TotalPhysicalvCPU}(N_t)$, and total nominal vCPUs must not exceed $2 \times \text{TotalPhysicalvCPU}(N_t)$.
3. **Machine Family Compatibility**:
   - The VM's machine series (e.g., `n2-standard-8` or `n2-custom-...`) must match the sole-tenant node's machine series (`n2-node-80-640`).
   - Minimum VM size on STNs is typically **2 vCPUs** (`micro`/`small` shared-core VMs cannot run on sole-tenant nodes).
4. **Maintenance Headroom Policy Check**:
   - If the Node Group uses `MIGRATE_WITHIN_NODE_GROUP` for host maintenance and does not allow GCP to dynamically surge an extra node during maintenance, keep sufficient free capacity across the group (or set `--max-nodes` in the autoscaler at least $N_{active} + 1$) so Google host maintenance events don't fail.

---

## 3. Live Migration on Sole-Tenant Nodes

### A. Automated Host Maintenance Policies
Configured at the Node Group level (`--maintenance-policy`):
- **`DEFAULT` (Migrate within node group)**: During host maintenance, GCP live-migrates VMs to another node in the group (or provisions a replacement node). Zero VM downtime.
- **`RESTART_IN_PLACE`**: GCP stops the VM, performs maintenance on the same physical server (`serverId` stays identical), and restarts the VM. Incurs downtime (~minutes), used when strict physical `serverId` pinning is required.
- **`MIGRATE_WITHIN_NODE_GROUP`**: Keeps VMs strictly within existing nodes of the node group during maintenance.

### B. Manual Live Migration (Used for Consolidation / Bin-Packing)
Compute Engine allows live-migrating a running VM from one sole-tenant node to another **without stopping the VM** and **with zero downtime**.

#### 1. Migrate to a Specific Target Node (Deterministic Bin-Packing)
```bash
gcloud compute instances update VM_NAME \
    --node=TARGET_NODE_NAME \
    --zone=ZONE
```
- **Why prefer `--node=TARGET_NODE_NAME` for consolidation?** It gives the bin-packing controller deterministic control over which exact node receives the VM, preventing two VMs from racing or landing back on a node scheduled for draining.

#### 2. Migrate to a Node Group (GCP Automatic Best-Fit)
```bash
gcloud compute instances update VM_NAME \
    --node-group=NODE_GROUP_NAME \
    --zone=ZONE
```
- When targeting `--node-group`, Compute Engine automatically selects the node in that group that has **enough available space** AND the **least amount of spare capacity** (native Best-Fit placement).

#### 3. REST API Equivalent (Python / Go Control Plane)
Use `instances.updateNodeAffinity` or `instances.update` (`PUT https://compute.googleapis.com/compute/v1/projects/{project}/zones/{zone}/instances/{instance}`):
```json
{
  "scheduling": {
    "nodeAffinities": [
      {
        "key": "compute.googleapis.com/node-name",
        "operator": "IN",
        "values": ["TARGET_NODE_NAME"]
      }
    ]
  }
}
```
> **Gotcha — Node Affinity Pinning**: If you pin a VM to `compute.googleapis.com/node-name = TARGET_NODE_NAME` to force a live migration, remember that while pinned to a specific node name, the VM cannot automatically failover to a *different* node name during unplanned maintenance unless its affinity is relaxed back to `compute.googleapis.com/node-group-name` after the old node is deleted!
> **Best Practice Workflow**:
> 1. Pin VM to `compute.googleapis.com/node-name = TARGET_NODE_NAME` to trigger live migration off `SOURCE_NODE_NAME`.
> 2. Wait for the ZoneOperation (`liveMigrate` / `update`) to reach `STATUS: DONE`.
> 3. Once all VMs are off `SOURCE_NODE_NAME`, delete `SOURCE_NODE_NAME` (`nodeGroups.deleteNodes`).
> 4. Optional: Update the VM's affinity back to `compute.googleapis.com/node-group-name = NODE_GROUP_NAME` so future GCP host maintenance can freely migrate it.

### C. Live Migration Blockers (When a VM Cannot Be Live Migrated)
Before attempting migration, inspect the VM metadata for these blockers:
- **GPUs attached**: VMs with GPUs cannot be live migrated.
- **Local SSDs**: Manual live migration between sole-tenant nodes generally does not support preserving Local SSD state (unless supported by specific machine series live migration).
- **Cross-Project Shared Node Groups**: Manual live migration between different projects using shared sole-tenant node groups is not supported.
- **Cross-Zone**: Live migration is strictly intra-zone.

---

## 4. Windows 10 and Windows 11 on Sole-Tenant Nodes

### A. Licensing Rules & Why STNs Are Mandatory
1. **No Pay-As-You-Go Client OS on GCP**: Google Cloud provides SPLA (pay-as-you-go) images for *Windows Server*, **never** for client desktop OSes (Windows 10 / Windows 11).
2. **Mandatory BYOL + Dedicated Hardware**: Under Microsoft Product Terms, Windows 10 and Windows 11 desktop VMs on Google Cloud (outside of native Azure Virtual Desktop) **must run on dedicated physical hardware (Sole-Tenant Nodes)** using Bring Your Own License (BYOL).
3. **Qualifying Licenses for Windows 10 / 11 VDI**:
   - **Windows 10/11 Enterprise E3 or E5** (Per-User subscription) or **Microsoft 365 E3/E5/F3** with VDA rights.
   - **Windows VDA (Virtual Desktop Access) Per-User** subscription for users connecting from non-qualifying endpoints/thin clients.

### B. Critical Gotcha: The Microsoft 90-Day License Reassignment Rule
- **Per-Core / Per-Server Licenses (e.g., Windows Server BYOL, SQL Server BYOL, or per-device host licenses)**:
  - Microsoft Product Terms prohibit reassigning a physical host license to a different physical server (`serverId`) more than **once every 90 days** (except due to permanent hardware failure).
  - **Impact on Consolidation**: If a node runs per-core/per-server licensed Windows workloads, **do not** repeatedly scale out a new physical node and shrink it a few hours later, or migrate per-server licensed VMs across newly allocated physical `serverId`s within 90 days, or the customer will owe Microsoft licenses for the peak number of unique physical `serverId`s touched in any 90-day window!
- **Per-User Windows 10/11 VDA / Enterprise E3/E5**:
  - Licensed per user rather than per physical CPU core, which makes dynamic VM consolidation across sole-tenant nodes much friendlier—**however**, your consolidation controller should still log every `serverId` transition in BigQuery/Cloud Audit Logs for Microsoft compliance audits (`GceInstanceDiagnostic`).

### C. Technical Requirements for Windows 10 & Windows 11 on GCP STNs
1. **Windows 11 Hardware Requirements (Mandatory)**:
   - **UEFI Firmware** + **Secure Boot** + **vTPM 2.0** (Enable **Shielded VM** features `--shielded-vtpm` and `--shielded-integrity-monitoring` on the imported image and instance).
   - Minimum 2 vCPUs, 4 GB RAM, 64 GB disk.
2. **Image Import & Drivers**:
   - Import custom `.vmdk` / `.vhdx` via `gcloud compute images import --byol --os=windows-10-x64-byol` or `--os=windows-11-x64-byol`.
   - Must have **Google Guest Environment for Windows** and **NetKVM / VirtIO / gVNIC** drivers installed so live migration network stun time (< 1–2 seconds) does not drop RDP/Citrix/Horizon VDI sessions.
3. **RDP / VDI Keep-Alive During Live Migration**:
   - During live migration, a brief blackout window (typically < 1 second, occasionally up to a few seconds for memory-heavy VMs) occurs during memory pre-copy convergence. Ensure Windows registry `TcpMaxDataRetransmissions` and VDI session reliability (e.g., Citrix EDT/HDX Session Reliability or Omnissa Blast Extreme) are enabled so active user desktop sessions do not disconnect.

---

## 5. Continuous Monitoring & Bin-Packing Consolidation Algorithm

### Step 1: Discover Current State (`list-nodes` & Instances)
Query the Node Group to list all physical nodes and their resident VMs:
```bash
gcloud compute sole-tenancy node-groups list-nodes NODE_GROUP_NAME \
    --zone=ZONE \
    --format="json(name, status, nodeType, instances, serverId, cpuOvercommitType)"
```
For each VM URI in `node.instances[]`, fetch the VM's `machineType` (vCPUs, memoryMB), `status` (`RUNNING`, `TERMINATED`), `scheduling`, and any migration blockers (GPUs, Local SSDs).

### Step 2: Calculate Lower-Bound Minimum Nodes Needed
Given $K$ active nodes of capacity $(C_{cpu}, C_{mem})$ and usable threshold $\alpha \in (0, 1]$ (e.g., $\alpha = 0.85$ for 15% safety headroom):
$$N_{min} = \max\left( \left\lceil \frac{\sum_{i} vCPU_i}{\alpha \cdot C_{cpu}} \right\rceil, \left\lceil \frac{\sum_{i} MEM_i}{\alpha \cdot C_{mem}} \right\rceil, \text{minNodesConfigured} \right)$$
If $K > N_{min}$, at least $K - N_{min}$ nodes are candidates for consolidation and deletion!

### Step 3: Select Candidate Node(s) to Drain & Run Best-Fit Decreasing (BFD) Simulation
1. **Filter Drainable Nodes**: Exclude any node that has an immovable VM (GPU, Local SSD, or `RESTART_IN_PLACE` lock).
2. **Sort Candidate Nodes Ascending by Load**: Rank nodes by lowest total utilized memory/vCPU (or fewest running VMs) so we minimize the number of live migrations needed.
3. **Dry-Run Bin-Packing (Best-Fit Decreasing)**:
   - Take the candidate node $N_{drain}$ with the lowest load.
   - Sort all VMs on $N_{drain}$ in **descending order** of size ($\max(vCPU/C_{cpu}, MEM/C_{mem})$).
   - For each VM, find the remaining active node $N_{target} \neq N_{drain}$ that:
     - Has enough free vCPU and Memory (respecting safety headroom $\alpha$), AND
     - Leaves the **smallest residual free capacity** after placing the VM (Best-Fit).
   - **Strict All-or-Nothing Rule**: Only proceed with migrating VMs off $N_{drain}$ if **100% of VMs** on $N_{drain}$ fit onto the remaining nodes in the dry-run simulation! Moving 3 out of 4 VMs and leaving 1 VM behind saves **\$0** because the node is still billed in full.

### Step 4: Execute Live Migrations Safely (With Distributed Lock & Cooldown)
1. Acquire a distributed lock for the `nodeGroup` (e.g., in Firestore or Cloud Storage) so two runs never migrate VMs simultaneously.
2. For each `(vm, target_node)` in the validated migration plan:
   - Call `compute.instances.update` (or `gcloud compute instances update VM --node=target_node --zone=ZONE`).
   - Poll the returned `zoneOperations.get` until `status == "DONE"`.
   - Re-query `nodeGroups.listNodes` to verify `vm` now appears on `target_node` and is healthy.
   - Wait a brief stabilization interval (e.g., 15–30 seconds) before migrating the next VM to avoid saturating Top-of-Rack (ToR) host migration bandwidth.

### Step 5: Verify Node is Empty & Relinquish / Delete the Specific Node
Once `N_drain` is verified to have **`instances: []` (0 VMs)**:
1. **Option A: Explicit Node Deletion via API / CLI (Immediate Billing Stop — Recommended)**
   Delete the exact empty node from the node group using `nodeGroups.deleteNodes`:
   ```bash
   gcloud compute sole-tenancy node-groups update NODE_GROUP_NAME \
       --zone=ZONE \
       --delete-nodes=DRAINED_NODE_NAME
   ```
   Or via Compute Engine REST API:
   ```http
   POST https://compute.googleapis.com/compute/v1/projects/{project}/zones/{zone}/nodeGroups/{nodeGroup}/deleteNodes
   Content-Type: application/json

   {
     "nodes": ["DRAINED_NODE_NAME"]
   }
   ```
2. **Option B: Native Node Group Autoscaler Scale-In**
   If `--autoscaler-mode=on` is enabled on the node group, once `DRAINED_NODE_NAME` has 0 VMs, the GCP autoscaler will automatically detect the empty node and delete it after its stabilization window. (Option A is preferred when you want immediate, deterministic relinquishment as soon as draining completes.)

---

## 6. Recommended Technology Stack to Build & Implement This

### Recommended Architecture: Serverless Event-Driven + Periodic Control Plane on GCP

```
+-----------------------+      +------------------------------------+
|   Cloud Scheduler     |      |  Cloud Audit Logs -> Eventarc      |
| (Every 10-15 minutes) |      | (instances.delete / stop / insert) |
+-----------+-----------+      +-----------------+------------------+
            |                                    |
            +-----------------+------------------+
                              v
               +-----------------------------+
               |   Cloud Run Service (Python |
               |   or Go) / Cloud Workflows  |
               |                             |
               | 1. Acquire Firestore Lock   |
               | 2. Query nodeGroups & VMs   |
               | 3. BFD Bin-Packing Solver   |
               | 4. Live Migrate VMs         |
               | 5. Verify 0 VMs on Source   |
               | 6. nodeGroups.deleteNodes   |
               +--------------+--------------+
                              |
         +--------------------+--------------------+
         v                    v                    v
+-----------------+  +-----------------+  +-----------------+
| Compute Engine  |  |    Firestore    |  |   BigQuery &    |
|   API (v1)      |  | (State, Locks & |  | Cloud Monitoring|
|                 |  |  90-Day ServerId|  | ($ Saved & Node |
|                 |  |  Cooldown Map)  |  |  Utilization)   |
+-----------------+  +-----------------+  +-----------------+
```

### Why This Stack Wins
| Component | Technology Choice | Why It Is Best for STN Consolidation |
| :--- | :--- | :--- |
| **Core Controller Runtime** | **Cloud Run (Python or Go)** (or **Cloud Workflows** + Cloud Run) | Live migrations can take 30–180 seconds per VM. Cloud Run jobs/services support up to 60-minute timeouts, zero idle cost, native Workload Identity IAM, and easy testing. |
| **Trigger Mechanism (Hybrid)** | **Eventarc (Cloud Audit Logs)** + **Cloud Scheduler** | **Eventarc** triggers consolidation shortly after a VM is stopped or deleted (`v1.compute.instances.delete` / `stop`), while **Cloud Scheduler** (every 15 mins) catches gradual drift and enforces cooldown windows. |
| **Bin-Packing Engine** | **Python (`google-cloud-compute` + `ortools` or custom Best-Fit Decreasing)** | Custom BFD handles 95% of homogeneous node groups in <10ms; Google **OR-Tools (`ortools.sat.python.cp_model`)** solves complex multi-constraint packing (vCPU, RAM, minNodeCpus, 90-day serverId affinity rules) optimally. |
| **State & Distributed Locking** | **Cloud Firestore** | Prevents concurrent migration races, tracks in-flight operations, and stores `serverId` assignment timestamps for Microsoft 90-day compliance tracking. |
| **Observability & Audit** | **Cloud Monitoring + BigQuery** | Exports custom metrics (`custom.googleapis.com/sole_tenancy/packing_efficiency`, `nodes_relinquished_count`) and logs every migration + node deletion for FinOps savings proof and Microsoft licensing audits. |
