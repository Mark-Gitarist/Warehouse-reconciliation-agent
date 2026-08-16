import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from main import (
    apply_decision,
    flatten_state_fields,
    process_event,
    reconcile,
    replay_inventory_changes,
)


ALLOWED_DECISIONS = {"ACCEPT", "MERGE", "ESCALATE"}


def make_order(
    status="pending",
    last_applied="2026-08-13T14:00:00Z",
    last_local_change_at=None,
    needs_review=False,
    shipping_address="10 High Street, Leeds LS1 1AA",
    tracking_number=None,
):
    return {
        "entity_id": "ORD-TEST",
        "entity_type": "order",
        "status": status,
        "shipping_address": shipping_address,
        "tracking_number": tracking_number,
        "last_applied_warehouse_as_of": last_applied,
        "last_local_change_at": last_local_change_at,
        "needs_review": needs_review,
    }


def make_order_snapshot(status, as_of, tracking_number=None, shipping_address=None):
    snapshot = {
        "snapshot_id": "wh-ord-test",
        "entity_type": "order",
        "entity_id": "ORD-TEST",
        "source": "warehouse",
        "as_of": as_of,
        "status": status,
        "tracking_number": tracking_number,
    }
    if shipping_address is not None:
        snapshot["shipping_address"] = shipping_address
    return snapshot


def make_inventory(
    quantity=50,
    last_applied="2026-08-13T14:00:00Z",
    last_local_change_at=None,
    needs_review=False,
):
    return {
        "entity_id": "SKU-TEST",
        "entity_type": "inventory",
        "quantity": quantity,
        "last_applied_warehouse_as_of": last_applied,
        "last_local_change_at": last_local_change_at,
        "needs_review": needs_review,
    }


def make_inventory_snapshot(quantity, as_of):
    return {
        "snapshot_id": "wh-inv-test",
        "entity_type": "inventory",
        "entity_id": "SKU-TEST",
        "source": "warehouse",
        "as_of": as_of,
        "quantity": quantity,
    }


def test_order_fresh_forward_status_accepts():
    local = make_order(status="pending")
    snapshot = make_order_snapshot(
        status="confirmed",
        as_of="2026-08-13T14:20:00Z",
    )

    result = reconcile(local, snapshot)

    assert result["decision"] == "ACCEPT"


def test_order_stale_snapshot_matching_status_merges():
    local = make_order(
        status="shipped",
        last_applied="2026-08-13T15:00:00Z",
        tracking_number="YDH-2201",
    )
    snapshot = make_order_snapshot(
        status="shipped",
        as_of="2026-08-13T15:00:00Z",
        tracking_number="YDH-2201",
    )

    result = reconcile(local, snapshot)

    assert result["decision"] == "MERGE"


def test_order_cancelled_vs_older_shipped_snapshot_escalates():
    local = make_order(
        status="cancelled",
        last_local_change_at="2026-08-13T14:40:00Z",
    )
    snapshot = make_order_snapshot(
        status="shipped",
        as_of="2026-08-13T14:35:00Z",
        tracking_number="RM-GB-0099182",
    )

    result = reconcile(local, snapshot)

    assert result["decision"] == "ESCALATE"


def test_inventory_fresh_snapshot_no_local_changes():
    local = make_inventory(quantity=198)
    snapshot = make_inventory_snapshot(
        quantity=198,
        as_of="2026-08-13T14:30:00Z",
    )

    result = reconcile(local, snapshot, local_events=[])

    assert result["decision"] == "ACCEPT"
    assert result["final_quantity"] == 198


def test_inventory_local_changes_after_snapshot_merge():
    local = make_inventory(quantity=46)
    snapshot = make_inventory_snapshot(
        quantity=50,
        as_of="2026-08-13T14:10:00Z",
    )
    local_events = [
        {"timestamp": "2026-08-13T14:12:00Z", "delta_quantity": -3},
        {"timestamp": "2026-08-13T14:18:00Z", "delta_quantity": -1},
    ]

    expected_quantity = replay_inventory_changes(snapshot, local_events)
    result = reconcile(local, snapshot, local_events)

    assert expected_quantity == 46
    assert result["decision"] == "MERGE"
    assert result["final_quantity"] == 46


def test_inventory_small_divergence_accepts_when_no_local_changes():
    local = make_inventory(quantity=200)
    snapshot = make_inventory_snapshot(
        quantity=198,
        as_of="2026-08-13T14:30:00Z",
    )

    result = reconcile(local, snapshot, local_events=[])

    assert result["decision"] == "ACCEPT"
    assert result["final_quantity"] == 198


def test_inventory_large_divergence_escalates():
    local = make_inventory(quantity=42)
    snapshot = make_inventory_snapshot(
        quantity=12,
        as_of="2026-08-13T14:30:00Z",
    )

    result = reconcile(local, snapshot, local_events=[])

    assert result["decision"] == "ESCALATE"
    assert "final_quantity" not in result


def test_inventory_stale_snapshot_merges():
    local = make_inventory(
        quantity=72,
        last_applied="2026-08-13T14:40:00Z",
    )
    snapshot = make_inventory_snapshot(
        quantity=80,
        as_of="2026-08-13T14:00:00Z",
    )

    result = reconcile(local, snapshot, local_events=[])
    updated = apply_decision(local, snapshot, result)

    assert result["decision"] == "MERGE"
    assert updated["quantity"] == 72
    assert updated["last_applied_warehouse_as_of"] == "2026-08-13T14:40:00Z"


def test_out_of_order_order_snapshot_does_not_roll_back():
    local = make_order(
        status="confirmed",
        last_applied="2026-08-13T13:00:00Z",
        tracking_number=None,
    )
    newer = make_order_snapshot(
        status="shipped",
        as_of="2026-08-13T15:00:00Z",
        tracking_number="DPD-441190",
    )
    older = make_order_snapshot(
        status="packed",
        as_of="2026-08-13T14:10:00Z",
    )

    first = reconcile(local, newer)
    local = apply_decision(local, newer, first)

    assert first["decision"] == "ACCEPT"
    assert local["status"] == "shipped"
    assert local["last_applied_warehouse_as_of"] == "2026-08-13T15:00:00Z"

    second = reconcile(local, older)
    local = apply_decision(local, older, second)

    assert second["decision"] == "ESCALATE"
    assert local["status"] == "shipped"
    assert local["tracking_number"] == "DPD-441190"
    assert local["last_applied_warehouse_as_of"] == "2026-08-13T15:00:00Z"
    assert local["needs_review"] is True


def test_out_of_order_inventory_snapshot_does_not_roll_back():
    local = make_inventory(
        quantity=72,
        last_applied="2026-08-13T13:00:00Z",
    )
    newer = make_inventory_snapshot(
        quantity=72,
        as_of="2026-08-13T14:40:00Z",
    )
    older = make_inventory_snapshot(
        quantity=80,
        as_of="2026-08-13T14:00:00Z",
    )

    first = reconcile(local, newer, local_events=[])
    local = apply_decision(local, newer, first)

    assert first["decision"] == "ACCEPT"
    assert local["quantity"] == 72
    assert local["last_applied_warehouse_as_of"] == "2026-08-13T14:40:00Z"

    second = reconcile(local, older, local_events=[])
    local = apply_decision(local, older, second)

    assert second["decision"] == "MERGE"
    assert local["quantity"] == 72
    assert local["last_applied_warehouse_as_of"] == "2026-08-13T14:40:00Z"


def test_apply_decision_accept_updates_order_state():
    local = make_order(status="pending")
    snapshot = make_order_snapshot(
        status="confirmed",
        as_of="2026-08-13T14:20:00Z",
    )
    result = {"decision": "ACCEPT", "reason": "Forward status."}

    updated = apply_decision(local, snapshot, result)

    assert updated["status"] == "confirmed"
    assert updated["last_applied_warehouse_as_of"] == "2026-08-13T14:20:00Z"
    assert local["status"] == "pending"


def test_apply_decision_merge_uses_final_quantity():
    local = make_inventory(quantity=46)
    snapshot = make_inventory_snapshot(
        quantity=50,
        as_of="2026-08-13T14:10:00Z",
    )
    result = {
        "decision": "MERGE",
        "reason": "Replay later sales.",
        "final_quantity": 46,
    }

    updated = apply_decision(local, snapshot, result)

    assert updated["quantity"] == 46
    assert updated["last_applied_warehouse_as_of"] == "2026-08-13T14:10:00Z"


def test_apply_decision_escalate_preserves_local_and_flags_review():
    local = make_order(
        status="cancelled",
        last_applied="2026-08-13T14:00:00Z",
        last_local_change_at="2026-08-13T14:40:00Z",
    )
    snapshot = make_order_snapshot(
        status="shipped",
        as_of="2026-08-13T14:35:00Z",
        tracking_number="RM-GB-0099182",
    )
    result = {"decision": "ESCALATE", "reason": "Cancel vs shipped."}

    updated = apply_decision(local, snapshot, result)

    assert updated["status"] == "cancelled"
    assert updated["tracking_number"] is None
    assert updated["last_applied_warehouse_as_of"] == "2026-08-13T14:00:00Z"
    assert updated["needs_review"] is True


def test_process_event_local_inventory_change_updates_quantity():
    local = make_inventory(quantity=50)
    local_events = []
    audit_log = []
    event = {
        "kind": "local_change",
        "entity_id": "SKU-TEST",
        "timestamp": "2026-08-13T14:12:00Z",
        "delta_quantity": -3,
    }

    updated = process_event(local, event, local_events, audit_log)

    assert updated["quantity"] == 47
    assert updated["last_local_change_at"] == "2026-08-13T14:12:00Z"
    assert len(local_events) == 1
    assert local_events[0]["delta_quantity"] == -3
    assert audit_log == []


def test_process_event_warehouse_snapshot_creates_audit_entry():
    local = make_order(status="pending")
    local_events = []
    audit_log = []
    event = {
        "kind": "warehouse_snapshot",
        "entity_id": "ORD-TEST",
        "snapshot": make_order_snapshot(
            status="confirmed",
            as_of="2026-08-13T14:20:00Z",
        ),
    }

    updated = process_event(local, event, local_events, audit_log)

    assert len(audit_log) == 1
    entry = audit_log[0]
    assert entry["decision"] in ALLOWED_DECISIONS
    assert "reasoning" in entry
    assert entry["local_state_before"]["status"] == "pending"
    assert entry["final_state"]["status"] == updated["status"]
    assert "snapshot" in entry


def test_feed_processes_successfully():
    feed_path = ROOT / "data" / "feed.json"
    feed = json.loads(feed_path.read_text(encoding="utf-8"))

    local_entities = {}
    all_events = []

    for scenario in feed["scenarios"]:
        for entity in scenario.get("initial_entities", []):
            local_entities[entity["entity_id"]] = flatten_state_fields(entity)
        all_events.extend(scenario.get("events", []))

    local_events = {entity_id: [] for entity_id in local_entities}
    audit_log = []

    for event in all_events:
        entity_id = event["entity_id"]
        if entity_id not in local_entities:
            continue

        event_to_process = json.loads(json.dumps(event))
        event_type = event_to_process.get("kind") or event_to_process.get("type")

        if event_type == "warehouse_snapshot":
            if "snapshot" in event_to_process:
                event_to_process["snapshot"] = flatten_state_fields(
                    event_to_process["snapshot"]
                )
            else:
                event_to_process = flatten_state_fields(event_to_process)

        local_entities[entity_id] = process_event(
            local_entities[entity_id],
            event_to_process,
            local_events[entity_id],
            audit_log,
        )

    assert len(all_events) > 0
    assert len(audit_log) > 0

    for entry in audit_log:
        assert entry["decision"] in ALLOWED_DECISIONS
        assert isinstance(entry["reasoning"], str)
        assert entry["reasoning"]
        assert "snapshot" in entry
        assert "local_state_before" in entry
        assert "final_state" in entry
