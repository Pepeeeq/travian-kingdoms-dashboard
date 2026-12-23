"""Conservative, auditable merchant shipment recommendations between own villages."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from optimizer import (
    EPSILON,
    RESOURCE_KEYS,
    RESOURCE_NAMES,
    VillageSimulation,
    complete_building_records,
    costs_affordable,
    data_of,
    hero_flat_production,
    integer,
    latest_village_entities,
    number,
    own_village_ids,
)


def merchant_data(cache: dict[str, dict[str, Any]], village_id: str) -> dict[str, float] | None:
    entity = cache.get(f"Merchants:{village_id}")
    if not entity:
        return None
    data = data_of(entity)
    values = {key: number(data.get(key)) for key in ("max", "inOffers", "inTransport", "carry", "speed")}
    if any(value is None for value in values.values()) or values["carry"] <= 0 or values["speed"] <= 0:
        return None
    values["free"] = max(0.0, values["max"] - values["inOffers"] - values["inTransport"])
    return values


def _endpoint(data: dict[str, Any], origin: bool) -> str | None:
    keys = (
        ("sourceVillageId", "fromVillageId", "originVillageId", "villageIdStart", "sourceId", "fromId", "originId")
        if origin else
        ("targetVillageId", "toVillageId", "destinationVillageId", "villageIdTarget", "targetId", "toId", "destinationId")
    )
    for key in keys:
        value = data.get(key)
        if isinstance(value, (str, int)):
            return str(value)
    for key in (("source", "from", "origin") if origin else ("target", "to", "destination")):
        nested = data.get(key)
        if isinstance(nested, dict):
            value = nested.get("villageId", nested.get("id"))
            if value is not None:
                return str(value)
        elif isinstance(nested, (str, int)):
            return str(nested)
    return None


def _movement_resources(data: dict[str, Any]) -> dict[str, float]:
    raw = None
    for key in ("resources", "transportedResources", "shipmentResources", "res"):
        if key in data:
            raw = data[key]
            break
    result = {key: 0.0 for key in RESOURCE_KEYS}
    if isinstance(raw, dict):
        for index, resource in enumerate(RESOURCE_KEYS, 1):
            value = raw.get(resource, raw.get(str(index)))
            amount = number(value)
            if amount is not None:
                result[resource] = max(0.0, amount)
    elif isinstance(raw, (list, tuple)):
        for index, resource in enumerate(RESOURCE_KEYS):
            if index < len(raw):
                amount = number(raw[index])
                if amount is not None:
                    result[resource] = max(0.0, amount)
    return result


def trade_shipments_in_flight(cache: dict[str, dict[str, Any]], now: float) -> dict[tuple[str, str], dict[str, float]]:
    """Resources already travelling between own villages, grouped by route."""
    result: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for name, entity in cache.items():
        entity_type = name.partition(":")[0]
        if entity_type not in {"Movement", "Troops", "TroopsMovementInfo"}:
            continue
        original = data_of(entity)
        data = original
        if entity_type == "Troops":
            movement = original.get("movement")
            if not isinstance(movement, dict) or not movement:
                continue
            data = {**original, **movement}
        origin = _endpoint(data, True)
        destination = _endpoint(data, False)
        if not origin or not destination:
            continue
        arrival = None
        for key in ("arrivalTime", "timeEnd", "finishTime", "timeFinish", "endTime", "arrival"):
            value = number(data.get(key))
            if value is not None:
                arrival = value
                break
        if arrival is None or arrival <= now:
            continue
        resources = _movement_resources(data)
        if not any(amount > 0 for amount in resources.values()):
            continue
        for resource, amount in resources.items():
            result[(origin, destination)][resource] += amount
    return result


def already_in_flight(
    candidate: dict[str, Any],
    in_flight: dict[tuple[str, str], dict[str, float]],
) -> bool:
    """A recommendation is obsolete when the same route already carries its full cargo."""
    sent = in_flight.get((str(candidate["source_id"]), str(candidate["destination_id"])))
    if not sent:
        return False
    for resource, amount in candidate["resources"].items():
        if sent.get(resource, 0.0) + EPSILON < float(amount):
            return False
    return True


def coordinates(data: dict[str, Any]) -> tuple[float, float] | None:
    for key in ("coordinates", "coordinate", "position"):
        value = data.get(key)
        if isinstance(value, dict):
            x, y = number(value.get("x")), number(value.get("y"))
            if x is not None and y is not None:
                return (x, y)
    x, y = number(data.get("x")), number(data.get("y"))
    return (x, y) if x is not None and y is not None else None


def travel_seconds(source: VillageSimulation, destination: VillageSimulation, merchant: dict[str, float]) -> float | None:
    start = coordinates(source.data)
    end = coordinates(destination.data)
    if start is None or end is None:
        return None
    distance = math.hypot(start[0] - end[0], start[1] - end[1])
    return distance / merchant["speed"] * 3600


def simulations(cache: dict[str, dict[str, Any]], now: float) -> dict[str, VillageSimulation]:
    own_ids = own_village_ids(cache)
    entities = latest_village_entities(cache, own_ids)
    grouped: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for name, entity in cache.items():
        if name.startswith("Building:"):
            data = data_of(entity)
            grouped[str(data.get("villageId", ""))][name] = data
    result: dict[str, VillageSimulation] = {}
    for village_id, entity in entities.items():
        try:
            buildings = complete_building_records(cache, village_id, grouped)
            result[village_id] = VillageSimulation(
                village_id, entity, buildings, cache.get(f"BuildingQueue:{village_id}", {}), now,
                hero_flat_production(cache, village_id, data_of(entity).get("playerId")),
            )
        except ValueError:
            continue
    return result


def reserve_for(village: VillageSimulation, next_item: dict[str, Any] | None, now: float) -> dict[str, float]:
    reserve = {key: 0.0 for key in RESOURCE_KEYS}
    if next_item:
        reserve.update({key: float(next_item["costs"][key]) for key in RESOURCE_KEYS})
    crop_rate = village.state(now, now)["rates"]["crop"]
    if crop_rate < 0:
        reserve["crop"] = max(reserve["crop"], -crop_rate * 2)
    return reserve


def build_transports(cache: dict[str, dict[str, Any]], now: float, optimizer_result: dict[str, Any] | None = None) -> dict[str, Any]:
    from optimizer import build_optimizer

    optimizer_result = optimizer_result or build_optimizer(cache, now)
    villages = simulations(cache, now)
    next_items = {item["village_id"]: item for item in optimizer_result.get("next_recommendations", [])}
    candidates: list[dict[str, Any]] = []

    for destination_id, next_item in next_items.items():
        destination = villages.get(destination_id)
        if destination is None or next_item["start_time"] <= now + 0.5:
            continue
        queue_ready = destination.queue_ready(2, now)
        if queue_ready is None:
            continue
        for source_id, source in villages.items():
            if source_id == destination_id:
                continue
            merchant = merchant_data(cache, source_id)
            if not merchant or merchant["free"] <= 0:
                continue
            travel = travel_seconds(source, destination, merchant)
            if travel is None or now + travel >= next_item["start_time"] - 1:
                continue
            source_state = source.state(now, now)
            source_free = reserve_for(source, next_items.get(source_id), now)
            arrival = now + travel
            new_start = max(arrival, queue_ready)
            if new_start >= next_item["start_time"] - 1:
                continue
            destination_arrival = destination.state(arrival, now)
            destination_payment = destination.state(new_start, now)
            needed = {
                resource: max(0.0, next_item["costs"][resource] - destination_payment["storage"][resource])
                for resource in RESOURCE_KEYS
            }
            if all(amount <= EPSILON for amount in needed.values()):
                continue
            resources: dict[str, float] = {}
            overflow_saved = 0.0
            for resource in RESOURCE_KEYS:
                available = max(0.0, source_state["storage"][resource] - source_free[resource])
                space = max(0.0, destination_arrival["capacities"][resource] - destination_arrival["storage"][resource])
                amount = min(needed[resource], available, space)
                if amount + EPSILON < needed[resource]:
                    break
                if amount > EPSILON:
                    resources[resource] = amount
                raw_source = source_state["storage"][resource] + source_state["rates"][resource] * travel / 3600
                raw_after = raw_source - amount
                overflow_saved += max(0.0, raw_source - source_state["capacities"][resource]) - max(0.0, raw_after - source_state["capacities"][resource])
            else:
                total = sum(resources.values())
                merchants_required = int(math.ceil(total / merchant["carry"] - EPSILON))
                if total <= EPSILON or merchants_required > merchant["free"]:
                    continue
                delivered_storage = dict(destination_payment["storage"])
                for resource, amount in resources.items():
                    delivered_storage[resource] += amount
                delivered_state = {"storage": delivered_storage, "capacities": destination_payment["capacities"]}
                if not costs_affordable(delivered_state, next_item["costs"]):
                    continue
                source_next = next_items.get(source_id)
                if source_next:
                    after_source = source.state(source_next["start_time"], now)
                    after_source["storage"] = dict(after_source["storage"])
                    for resource, amount in resources.items():
                        after_source["storage"][resource] -= amount
                    if not costs_affordable(after_source, source_next["costs"]):
                        continue
                candidates.append({
                    "type": "building",
                    "source_id": source_id, "source_name": str(source.data.get("name", source_id)),
                    "destination_id": destination_id, "destination_name": str(destination.data.get("name", destination_id)),
                    "resources": resources, "merchants": merchants_required, "carry": merchant["carry"],
                    "travel_seconds": travel, "arrival_time": arrival,
                    "building": next_item["building_name"], "slot": next_item["slot"], "target_level": next_item["target_level"],
                    "previous_start": next_item["start_time"], "new_start": new_start,
                    "benefit_seconds": next_item["start_time"] - new_start,
                    "overflow_saved": overflow_saved,
                    "reason": f"Dřívější stavba {next_item['building_name']} na úroveň {next_item['target_level']}",
                })

    for source_id, source in villages.items():
        merchant = merchant_data(cache, source_id)
        if not merchant or merchant["free"] <= 0:
            continue
        source_state = source.state(now, now)
        reserve = reserve_for(source, next_items.get(source_id), now)
        for destination_id, destination in villages.items():
            if destination_id == source_id:
                continue
            travel = travel_seconds(source, destination, merchant)
            if travel is None:
                continue
            arrival = now + travel
            destination_arrival = destination.state(arrival, now)
            for resource in RESOURCE_KEYS:
                rate = source_state["rates"][resource]
                if rate <= EPSILON:
                    continue
                free = max(0.0, source_state["storage"][resource] - reserve[resource])
                raw = source_state["storage"][resource] + rate * travel / 3600
                overflow = max(0.0, raw - source_state["capacities"][resource])
                space = max(0.0, destination_arrival["capacities"][resource] - destination_arrival["storage"][resource])
                if free <= EPSILON or overflow <= EPSILON or space <= EPSILON:
                    continue
                amount = min(free, overflow, space, merchant["free"] * merchant["carry"])
                if amount <= EPSILON:
                    continue
                merchants_required = int(math.ceil(amount / merchant["carry"] - EPSILON))
                if merchants_required > merchant["free"]:
                    continue
                source_next = next_items.get(source_id)
                if source_next:
                    after_source = source.state(source_next["start_time"], now)
                    after_source["storage"] = dict(after_source["storage"])
                    after_source["storage"][resource] -= amount
                    if not costs_affordable(after_source, source_next["costs"]):
                        continue
                candidates.append({
                    "type": "overflow",
                    "source_id": source_id, "source_name": str(source.data.get("name", source_id)),
                    "destination_id": destination_id, "destination_name": str(destination.data.get("name", destination_id)),
                    "resources": {resource: amount}, "merchants": merchants_required,
                    "carry": merchant["carry"], "travel_seconds": travel, "arrival_time": arrival,
                    "previous_start": None, "new_start": arrival,
                    "benefit_seconds": 0.0, "overflow_saved": amount,
                    "reason": f"Zamezení ztráty {amount:.0f} {RESOURCE_NAMES[resource]} při přetečení",
                })

    in_flight = trade_shipments_in_flight(cache, now)
    candidates = [item for item in candidates if not already_in_flight(item, in_flight)]
    candidates.sort(key=lambda item: (-item["benefit_seconds"], -item["overflow_saved"], item["travel_seconds"], item["source_name"], item["destination_name"]))
    accepted: list[dict[str, Any]] = []
    remaining: dict[tuple[str, str], float] = {}
    for village_id, village in villages.items():
        reserve = reserve_for(village, next_items.get(village_id), now)
        state = village.state(now, now)
        for resource in RESOURCE_KEYS:
            remaining[(village_id, resource)] = max(0.0, state["storage"][resource] - reserve[resource])
    allocated: dict[tuple[str, str], float] = defaultdict(float)
    used_merchants: dict[str, int] = defaultdict(int)
    used_destination_resources: set[tuple[str, str]] = set()
    used_buildings: set[str] = set()
    used_overflow: set[tuple[str, str]] = set()
    for candidate in candidates:
        source_id = candidate["source_id"]
        resources = candidate["resources"]
        building_key = f"{candidate['destination_id']}:{candidate.get('slot', '')}:{candidate.get('target_level', '')}" if candidate["type"] == "building" else ""
        if building_key in used_buildings:
            continue
        if candidate["type"] == "overflow" and any(
            (candidate["destination_id"], resource) in used_destination_resources or (source_id, resource) in used_overflow
            for resource in resources
        ):
            continue
        if any(amount > remaining[(source_id, resource)] + EPSILON for resource, amount in resources.items()):
            continue
        source_next = next_items.get(source_id)
        if source_next:
            after_source = villages[source_id].state(source_next["start_time"], now)
            after_source["storage"] = dict(after_source["storage"])
            for resource, amount in resources.items():
                after_source["storage"][resource] -= allocated[(source_id, resource)] + amount
            if not costs_affordable(after_source, source_next["costs"]):
                continue
        merchant = merchant_data(cache, source_id)
        if not merchant or used_merchants[source_id] + candidate["merchants"] > merchant["free"]:
            continue
        accepted.append(candidate)
        for resource, amount in resources.items():
            remaining[(source_id, resource)] -= amount
            allocated[(source_id, resource)] += amount
            used_destination_resources.add((candidate["destination_id"], resource))
            if candidate["type"] == "overflow":
                used_overflow.add((source_id, resource))
        used_merchants[source_id] += candidate["merchants"]
        if building_key:
            used_buildings.add(building_key)
    accepted.sort(key=lambda item: (
        item.get("send_time", now), item["arrival_time"], item["source_name"], item["destination_name"],
    ))
    result = {
        "status": "calculated" if accepted else "no_beneficial_route",
        "transports": accepted,
        "candidate_count": len(candidates),
        "limitations": [
            "Jde o konzervativní zásilky nad uzavřeným snapshotem, ne o důkaz globálně optimálního přepravního plánu.",
            "Zdrojová rezerva zahrnuje vlastní plánované platby, cenu další doporučené stavby a dvě hodiny záporné produkce obilí.",
            "Nezahrnuje trh, cizí vesnice, ruční změny ani automatické odeslání zásilek.",
        ],
    }
    return result
