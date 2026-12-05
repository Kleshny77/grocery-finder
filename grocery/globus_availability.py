"""Globus storefront status in the selected store's online catalog."""

STATES = {1: "available", 2: "temporarily_unavailable", 4: "unavailable"}
ORDER_UNAVAILABLE = {"unavailable", "temporarily_unavailable"}
SCOPE = "selected_store_catalog"
EVIDENCE = "globus_storefront_state_id"


def storefront_availability(row, *, sku, store_id, stamp):
    state_id = row.get("state_id")
    if type(state_id) is not int or (state := STATES.get(state_id)) is None:
        return None
    active = row.get("active")
    if active is not None and active is not (state == "available"):
        return None
    return {"scope": SCOPE, "evidence": EVIDENCE, "state": state, "state_id": state_id,
            "sku": sku, "store_id": store_id, "observed_at": stamp, "physical_stock_verified": False}


def matching_storefront_status(value, *, sku, store_id):
    if not isinstance(value, dict):
        return None
    state_id = value.get("state_id")
    stamp = value.get("observed_at")
    if (value.get("scope") != SCOPE or value.get("evidence") != EVIDENCE
            or value.get("physical_stock_verified") is not False
            or value.get("sku") != sku or value.get("store_id") != store_id
            or type(state_id) is not int or (state := STATES.get(state_id)) is None
            or value.get("state") != state or not isinstance(stamp, str)):
        return None
    return state
