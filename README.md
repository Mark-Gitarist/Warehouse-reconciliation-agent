# Warehouse Reconciliation Agent

Keeps a consistent local view of orders and inventory when warehouse snapshots arrive late, duplicated, or out of order.

## 1. Overview

The warehouse and the local system do not share one clock or one queue. A warehouse snapshot can describe the past. A local sale, address change, or cancellation can happen after that snapshot was taken, and still arrive first.

This agent reads a mixed event feed and, for each warehouse snapshot, chooses one of:

- **ACCEPT** — the snapshot is newer and can safely replace the relevant local fields
- **MERGE** — keep local state (stale but harmless snapshot), or keep later local inventory deltas replayed onto a fresh warehouse count
- **ESCALATE** — do not overwrite local state; flag the entity for review

Every warehouse decision is written to an audit log.

## 2. Problem

Using “whatever snapshot arrived last” is unsafe. Arrival order is not the same as warehouse time.

- `received_at` is when the agent saw the event
- `as_of` is when the warehouse believed that state was true

The feed is processed in **arrival order** (the order events appear in the file). Events are not sorted by `as_of`. A packed picture from 14:10 can arrive after a shipped picture from 15:00. Applying the late packed picture would roll the order backwards.

## 3. Architecture

```
data/feed.json
    → main()
    → flatten_state_fields()
    → process_event()
    → reconcile()
    → apply_decision()
    → output/audit_log.json
```

| Function | Role |
| --- | --- |
| `main()` | Loads the feed, walks events in file order, writes the audit log |
| `flatten_state_fields()` | Lifts nested `state` fields to the top level and maps `quantity_on_hand` to `quantity` |
| `process_event()` | Applies a local change, or runs reconcile + apply for a warehouse snapshot |
| `reconcile()` | Dispatches to order or inventory rules and returns a decision |
| `reconcile_order()` | Compares statuses and snapshot freshness |
| `reconcile_inventory()` | Replays local quantity deltas and measures the remaining gap |
| `replay_inventory_changes()` | `warehouse quantity + deltas after as_of` |
| `apply_decision()` | Updates local state from the decision, without recalculating it |

`main()` accepts either a `scenarios` list or a single feed with top-level `initial_entities` and `events`. Events whose `entity_id` is not in the initial set are skipped.

## 4. Entity Types

### Orders

Status moves forward:

`pending → confirmed → packed → shipped → delivered`

`cancelled` is terminal. Statuses are not numbers, so they cannot be averaged or “mostly merged”. A later local cancel must not be overwritten by an older shipped snapshot.

Order ACCEPT copies the snapshot’s business fields (status, address, notes, tracking number, and so on) onto local. There is no field-level merge that keeps a newer local address while taking warehouse status.

### Inventory

Quantity is numeric. Local sales and receipts are signed deltas. Replay is:

```
warehouse quantity
+ local changes with timestamp > snapshot.as_of
= expected quantity
```

A small remaining gap with no later local sales can be accepted as the new warehouse count. Later local deltas are replayed and merged. A large unexplained gap is escalated.

## 5. Reconciliation Strategy

### Snapshot freshness

Compare `snapshot.as_of` with `last_applied_warehouse_as_of`.

- Newer `as_of` → a candidate to apply or merge
- `as_of` at or before the last applied picture → stale. Matching order status is a no-op merge. A conflicting stale status escalates. Stale inventory does not roll quantity backwards.

### Divergence magnitude

The inventory rule uses a hardcoded absolute gap of **5**:

- gap **0** or **≤ 5** → ACCEPT (no later local deltas) or MERGE (later local deltas were replayed)
- gap **> 5** → ESCALATE

`data/feed.json` also documents a 5% relative gap and a 15-minute local hot-change window. Those values are not read or applied by the code.

### Entity type

Orders use legal status transitions. Inventory uses replayed quantity. Mixing those rules would either ship a cancelled order or treat a status string as a number.

### Local change recency

If a local cancel happens after `snapshot.as_of`, accepting the warehouse status would erase a newer user action. Recent local inventory deltas are replayed onto the warehouse count instead of being dropped.

## 6. Decisions

### ACCEPT

The snapshot is newer than `last_applied_warehouse_as_of` and can safely replace the relevant local fields. `last_applied_warehouse_as_of` becomes `snapshot.as_of`.

For an order, that is a matching status, or a legal forward status step (`pending` → `confirmed` → `packed` → `shipped` → `delivered`). For inventory, that is a fresh count with no local quantity changes after `as_of` and a gap of 0 or ≤ 5.

### MERGE

Used when local data should be kept, or when a fresh inventory count must be combined with later local deltas.

- **Orders:** a stale snapshot whose status already matches local. Local fields are left unchanged. `last_applied_warehouse_as_of` is not moved backward.
- **Inventory:** a stale snapshot (local quantity is kept), or a fresh snapshot with later local deltas. In the fresh case, `quantity` becomes `final_quantity` from replay (`warehouse quantity + later local deltas`) and `last_applied_warehouse_as_of` advances.

### ESCALATE

The correct state cannot be chosen automatically (cancelled vs shipped, backward status, inventory gap above 5). Local fields stay as they are. `needs_review` is set to `true`.

## 7. Out-of-order snapshots

Snapshot A: `as_of = 14:20`  
Snapshot B: `as_of = 14:10`

If A is applied first, B is stale. B must not replace A’s state. Freshness is decided by `as_of`, not by which message arrived last.

## 8. Audit Trail

Each warehouse snapshot appends one record:

```json
{
  "snapshot": { "entity_id": "ORD-1001", "as_of": "2026-08-13T14:20:00Z", "status": "confirmed" },
  "local_state_before": { "status": "pending" },
  "decision": "ACCEPT",
  "reasoning": "The warehouse snapshot is newer and represents a valid forward transition from 'pending' to 'confirmed'.",
  "final_state": { "status": "confirmed" }
}
```

A reviewer can see the picture that arrived, what local state was, why the agent chose, and what was stored — without rerunning the program. Local changes do not write audit rows.

## 9. Running the Project

From the project root:

```bash
python main.py
```

On Windows, if `python` is not on PATH:

```bash
py main.py
```

Output is written to `output/audit_log.json`.

Terminal summary:

```
Events processed: ...
ACCEPT: ...
MERGE: ...
ESCALATE: ...
```

Counts depend on the current `data/feed.json`. `Events processed` includes local changes and warehouse snapshots.

## 10. Running Tests

```bash
pytest
```

or:

```bash
py -m pytest
```

The tests cover order and inventory decisions, `apply_decision()`, `process_event()`, out-of-order snapshots, and one integration run of `data/feed.json`. They use small fixtures rather than depending on scenario counts in the feed.

## 11. Project Structure

```
AI_agent_LEC/
├── main.py
├── data/
│   ├── feed.json          # the feed main.py actually loads
│   └── warehouse/         # unused stubs; not read at runtime
├── output/
│   └── audit_log.json
├── tests/
│   └── test_reconciliation.py
└── README.md
```

## 12. Design Decisions / Trade-offs

- **JSON files, not a database.** The demo is a finite feed. Files are easy to inspect and diff.
- **Embedded snapshots.** `main.py` reads only `data/feed.json`. Files under `data/warehouse/` are optional stubs for a future on-demand fetch; they are not loaded today. No HTTP client is required to exercise the rules.
- **Deterministic rules, no LLM.** The same snapshot and local state always produce the same decision. That makes the audit log reviewable.

## 13. What I Would Do With More Time

- Persist entities and the audit log in a real store
- Consume a live warehouse queue or API
- Validate events against a schema on ingest
- Field-level order merge (for example keep a newer local address while taking warehouse status)
- Use the documented relative gap and hot-window thresholds in the inventory rule
- Idempotent snapshot handling and duplicate detection
- Monitoring and alerting on escalate volume
- Property-based tests for replay and freshness
