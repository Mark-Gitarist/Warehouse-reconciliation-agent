import copy
import json
from datetime import datetime
from pathlib import Path

def reconcile(local, snapshot, local_events=None):

    if local["entity_type"] == "order":
        return reconcile_order(local, snapshot)

    if local["entity_type"] == "inventory":
        return reconcile_inventory(local, snapshot, local_events or [])

    return "ESCALATE"

def reconcile_order(local, snapshot):

    local_status = local["status"]
    warehouse_status = snapshot["status"]

    snapshot_is_stale = snapshot["as_of"] <= local["last_applied_warehouse_as_of"]

    if snapshot_is_stale:
        if local_status == warehouse_status:
            return {
                "decision": "MERGE",
                "reason": (
                    "The warehouse snapshot is stale (its as_of is not newer than the last "
                    f"applied warehouse picture) and both sides already have status "
                    f"'{local_status}', so it is safe to keep the local order state."
                )
            }

        return {
            "decision": "ESCALATE",
            "reason": (
                "The warehouse snapshot is stale (its as_of is not newer than the last "
                f"applied warehouse picture), but local status '{local_status}' differs "
                f"from warehouse status '{warehouse_status}', so this conflict is unsafe "
                "to reconcile automatically."
            )
        }


    if local_status == warehouse_status:
        return {
            "decision": "ACCEPT",
            "reason": (
                "The warehouse snapshot is newer than the last applied warehouse picture "
                f"and the statuses already match ('{local_status}'), so it is a safe "
                "forward update to accept."
            )
        }

    if (
        local_status == "cancelled"
        and snapshot["as_of"] < local["last_local_change_at"]
    ):
        return {
            "decision": "ESCALATE",
            "reason": (
                "The warehouse snapshot is older than the local cancellation. Accepting "
                f"warehouse status '{warehouse_status}' would overwrite a later local "
                "cancel, which is unsafe to reconcile automatically."
            )
        }

    status_order = [
        "pending",
        "confirmed",
        "packed",
        "shipped",
        "delivered"
    ]

    #To compare the status of the order in warehouse and local

    if (
        local_status in status_order
        and warehouse_status in status_order
    ):
        local_position = status_order.index(local_status)
        warehouse_position = status_order.index(warehouse_status)

        if warehouse_position > local_position:
            return {
                "decision": "ACCEPT",
                "reason": (
                    "The warehouse snapshot is newer and represents a valid forward "
                    f"transition from '{local_status}' to '{warehouse_status}'."
                )
            }

        return {
            "decision": "ESCALATE",
            "reason": (
                "The warehouse snapshot is newer, but status "
                f"'{warehouse_status}' is not a valid forward transition from local "
                f"status '{local_status}', so this change is unsafe to apply automatically."
            )
        }

    return {
        "decision": "ESCALATE",
        "reason": (
            "The warehouse snapshot is newer, but local status "
            f"'{local_status}' and warehouse status '{warehouse_status}' are not a "
            "valid forward workflow transition, so this conflict is unsafe to "
            "reconcile automatically."
        )
    }

#To replay the inventory changes that happened after the snapshot
def replay_inventory_changes(snapshot, local_events):

    quantity = snapshot["quantity"]

    for event in local_events:

        if event["timestamp"] > snapshot["as_of"]:
            quantity += event["delta_quantity"]

    return quantity

#To reconcile the inventory
def reconcile_inventory(local, snapshot, local_events):

    if snapshot["as_of"] <= local["last_applied_warehouse_as_of"]:
        local_quantity = local["quantity"]
        snapshot_quantity = snapshot["quantity"]
        if local_quantity == snapshot_quantity:
            quantity_note = (
                f"Local quantity {local_quantity} already matches the warehouse count."
            )
        else:
            quantity_note = (
                f"Local quantity {local_quantity} differs from warehouse count "
                f"{snapshot_quantity}, but the snapshot is not newer so local is kept."
            )
        return {
            "decision": "MERGE",
            "reason": (
                "The warehouse snapshot is stale (its as_of is not newer than the last "
                f"applied warehouse picture). {quantity_note}"
            )
        }

    expected_quantity = replay_inventory_changes(
        snapshot,
        local_events
    )

    gap = abs(expected_quantity - local["quantity"])
    local_quantity = local["quantity"]
    snapshot_quantity = snapshot["quantity"]
    had_local_changes_after_snapshot = any(
        event["timestamp"] > snapshot["as_of"]
        for event in local_events
    )

    if had_local_changes_after_snapshot:
        local_change_note = (
            "Local quantity changes happened after the snapshot and were replayed "
            f"onto the warehouse count of {snapshot_quantity}."
        )
        safe_decision = "MERGE"
        safe_outcome = "merge"
    else:
        local_change_note = (
            "No local quantity changes happened after the snapshot."
        )
        safe_decision = "ACCEPT"
        safe_outcome = "accept"

    if gap == 0:
        return {
            "decision": safe_decision,
            "reason": (
                "The warehouse snapshot is newer. "
                f"{local_change_note} "
                f"Expected quantity {expected_quantity} matches local quantity "
                f"{local_quantity}, so it is safe to {safe_outcome}."
            ),
            "final_quantity": expected_quantity
        }

    if gap <= 5:
        return {
            "decision": safe_decision,
            "reason": (
                "The warehouse snapshot is newer. "
                f"{local_change_note} "
                f"Local quantity is {local_quantity} and expected quantity is "
                f"{expected_quantity} (gap of {gap}), which is within the small-gap "
                f"threshold of 5, so it is safe to {safe_outcome}."
            ),
            "final_quantity": expected_quantity
        }

    return {
        "decision": "ESCALATE",
        "reason": (
            "The warehouse snapshot is newer. "
            f"{local_change_note} "
            f"Local quantity is {local_quantity} and expected quantity is "
            f"{expected_quantity} (gap of {gap}), which is larger than the "
            "small-gap threshold of 5, so this difference is unsafe to "
            "reconcile automatically."
        )
    }


#To apply ACCEPT, MERGE, or ESCALATE to the local state
def apply_decision(local, snapshot, result):

    updated = copy.deepcopy(local)
    decision = result["decision"]

    if decision == "ESCALATE":
        updated["needs_review"] = True
        return updated

    # These keys describe the snapshot itself, not the order/inventory fields.
    snapshot_metadata_keys = {
        "as_of",
        "snapshot_id",
        "source",
        "warehouse_seq",
        "entity_id",
        "entity_type"
    }

    if decision == "ACCEPT":
        for key, value in snapshot.items():
            if key not in snapshot_metadata_keys:
                updated[key] = copy.deepcopy(value)

        if "final_quantity" in result:
            updated["quantity"] = result["final_quantity"]

        updated["last_applied_warehouse_as_of"] = snapshot["as_of"]
        return updated

    if decision == "MERGE":
        if "final_quantity" in result:
            updated["quantity"] = result["final_quantity"]

        if snapshot["as_of"] > updated["last_applied_warehouse_as_of"]:
            updated["last_applied_warehouse_as_of"] = snapshot["as_of"]

        return updated

    return updated


#To apply one local change or one warehouse snapshot
def process_event(local, event, local_events, audit_log):

    event_type = event.get("kind")
    if event_type is None:
        event_type = event.get("type")

    if event_type == "local_change":
        timestamp = event.get("timestamp")
        if timestamp is None and "change" in event:
            timestamp = event["change"].get("timestamp")
        if timestamp is None:
            timestamp = event.get("received_at")

        if local["entity_type"] == "inventory":
            if "delta_quantity" in event:
                delta_quantity = event["delta_quantity"]
            else:
                delta_quantity = event["change"]["patch"]["delta_quantity"]

            local["quantity"] = local["quantity"] + delta_quantity
            local["last_local_change_at"] = timestamp

            recorded_event = copy.deepcopy(event)
            recorded_event["timestamp"] = timestamp
            recorded_event["delta_quantity"] = delta_quantity
            local_events.append(recorded_event)

        if local["entity_type"] == "order":
            if "change" in event and "patch" in event["change"]:
                patch = event["change"]["patch"]
            else:
                patch = event

            if "status" in patch:
                local["status"] = patch["status"]
            if "shipping_address" in patch:
                local["shipping_address"] = patch["shipping_address"]
            if "notes" in patch:
                local["notes"] = patch["notes"]
            if "tracking_number" in patch:
                local["tracking_number"] = patch["tracking_number"]

            local["last_local_change_at"] = timestamp

        return local

    if event_type == "warehouse_snapshot":
        if "snapshot" in event:
            snapshot = event["snapshot"]
        else:
            snapshot = event

        local_before = copy.deepcopy(local)

        result = reconcile(local, snapshot, local_events)

        if not isinstance(result, dict):
            result = {
                "decision": result,
                "reason": "This entity type cannot be reconciled automatically."
            }

        final_state = apply_decision(local, snapshot, result)

        for key, value in final_state.items():
            local[key] = value

        audit_entry = {
            "snapshot": copy.deepcopy(snapshot),
            "local_state_before": local_before,
            "decision": result["decision"],
            "reasoning": result["reason"],
            "final_state": copy.deepcopy(final_state)
        }
        audit_log.append(audit_entry)

        return local

    return local


# Feed records keep order/inventory fields inside "state".
# The reconcile functions already expect those fields on the top level.
def flatten_state_fields(record):

    prepared = copy.deepcopy(record)
    state = prepared.get("state")

    if isinstance(state, dict):
        for key, value in state.items():
            prepared[key] = value

        if "quantity_on_hand" in prepared:
            prepared["quantity"] = prepared["quantity_on_hand"]

    return prepared


def main():

    base_dir = Path(__file__).parent
    feed_path = base_dir / "data" / "feed.json"
    output_path = base_dir / "output" / "audit_log.json"

    feed = json.loads(feed_path.read_text(encoding="utf-8"))

    local_entities = {}
    all_events = []

    if "scenarios" in feed:
        for scenario in feed["scenarios"]:
            for entity in scenario.get("initial_entities", []):
                local_entities[entity["entity_id"]] = flatten_state_fields(entity)
            all_events.extend(scenario.get("events", []))
    else:
        for entity in feed["initial_entities"]:
            local_entities[entity["entity_id"]] = flatten_state_fields(entity)
        all_events = feed["events"]

    # One list per entity so one SKU's sales are never replayed onto another SKU.
    local_events = {
        entity_id: []
        for entity_id in local_entities
    }
    audit_log = []
    events_processed = 0

    for event in all_events:
        entity_id = event["entity_id"]

        if entity_id not in local_entities:
            continue

        if entity_id not in local_events:
            local_events[entity_id] = []

        event_to_process = copy.deepcopy(event)
        event_type = event_to_process.get("kind")
        if event_type is None:
            event_type = event_to_process.get("type")

        if event_type == "warehouse_snapshot":
            if "snapshot" in event_to_process:
                event_to_process["snapshot"] = flatten_state_fields(
                    event_to_process["snapshot"]
                )
            else:
                event_to_process = flatten_state_fields(event_to_process)

        updated_entity = process_event(
            local_entities[entity_id],
            event_to_process,
            local_events[entity_id],
            audit_log
        )
        local_entities[entity_id] = updated_entity
        events_processed += 1

    accept_count = 0
    merge_count = 0
    escalate_count = 0

    for entry in audit_log:
        decision = entry["decision"]
        if decision == "ACCEPT":
            accept_count += 1
        elif decision == "MERGE":
            merge_count += 1
        elif decision == "ESCALATE":
            escalate_count += 1

    output_path.parent.mkdir(exist_ok=True)
    with output_path.open("w", encoding="utf-8") as output_file:
        json.dump(audit_log, output_file, indent=2)

    print("Events processed:", events_processed)
    print("ACCEPT:", accept_count)
    print("MERGE:", merge_count)
    print("ESCALATE:", escalate_count)


if __name__ == "__main__":
    main()