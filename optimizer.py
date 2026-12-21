"""Deterministic building recommendations from live Travian Kingdoms cache entities.

The game supplies upgrade costs, upgrade times and effect tables in Building
entities. This module deliberately uses those values instead of copied wiki
formulas. Unknown or missing values are reported, never silently replaced with
made-up game constants.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from collections import defaultdict
from typing import Any, Iterable

RESOURCE_KEYS = ("wood", "clay", "iron", "crop")
RESOURCE_TYPES = {1: "wood", 2: "clay", 3: "iron", 4: "crop"}
RESOURCE_NAMES = {"wood": "Dřevo", "clay": "Hlína", "iron": "Železo", "crop": "Obilí"}
FIELD_NAMES = {1: "Dřevorubec", 2: "Hliněný důl", 3: "Železný důl", 4: "Obilné pole"}
BONUS_BUILDINGS = {5: "wood", 6: "clay", 7: "iron", 8: "crop", 9: "crop"}
MILITARY_BUILDINGS = {19: "Kasárna", 20: "Stáje", 21: "Dílna", 29: "Velká kasárna", 30: "Velké stáje"}
# Official ×1 tables from https://tk-kb.kingdoms.com/main.js and
# https://support.kingdoms.com/en/articles/23-culture-points.
BASE_PRODUCTION_X1 = (5, 9, 15, 22, 33, 50, 70, 100, 145, 200, 280, 375, 495, 635, 800, 1000, 1300, 1600, 2000, 2500)
CP_THRESHOLDS_X1 = (
    0, 1000, 5000, 10000, 20000, 40000, 70000, 110000, 150000, 210000,
    270000, 350000, 430000, 530000, 640000, 750000, 880000, 1030000, 1180000,
    1350000, 1530000, 1720000, 1930000, 2150000, 2390000, 2640000, 2900000,
    3170000, 3470000, 3770000, 4090000, 4430000, 4780000, 5150000, 5530000,
    5930000, 6340000, 6770000, 7220000, 7680000, 8160000, 8650000, 9170000,
    9690000, 10240000, 10800000, 11380000, 11980000, 12600000, 13230000,
)
SETTLER_COSTS = {
    1: {"wood": 3500, "clay": 3000, "iron": 4500, "crop": 0},
    2: {"wood": 4000, "clay": 3500, "iron": 3200, "crop": 0},
    3: {"wood": 3000, "clay": 4000, "iron": 3000, "crop": 0},
}
EPSILON = 1e-7


def number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def integer(value: Any) -> int | None:
    result = number(value)
    if result is None or abs(result - round(result)) > EPSILON:
        return None
    return int(round(result))


def data_of(entity: dict[str, Any]) -> dict[str, Any]:
    data = entity.get("data", {})
    return data if isinstance(data, dict) else {}


def resource_map(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, float] = {}
    for index, key in RESOURCE_TYPES.items():
        raw = value.get(str(index), value.get(index))
        parsed = number(raw)
        if parsed is None:
            return None
        result[key] = parsed
    return result


def own_village_ids(cache: dict[str, dict[str, Any]]) -> set[str]:
    collection = data_of(cache.get("Collection:Village:own", {}))
    if integer(collection.get("operation", 1)) != 1:
        return set()
    result: set[str] = set()

    def visit(items: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", ""))
            if name.startswith("Village:"):
                result.add(name.split(":", 1)[1])
            nested = item.get("data")
            if isinstance(nested, dict):
                visit(nested.get("cache"), depth + 1)

    visit(collection.get("cache"))
    return result


def active_queue_records(queue_data: dict[str, Any], now: float) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    queues = queue_data.get("queues", {})
    if not isinstance(queues, dict):
        return records
    for queue_name, queue_records in queues.items():
        # Types 1 and 2 are the ordinary infrastructure/resource queues. Type 4
        # records in observed packets coexist with free ordinary slots and are
        # not treated as blocking construction slots.
        if str(queue_name) not in {"1", "2"} or not isinstance(queue_records, list):
            continue
        for record in queue_records:
            if not isinstance(record, dict):
                continue
            finished = number(record.get("finished"))
            if finished is None or finished <= now or record.get("waiting") is True:
                continue
            records.append(record)
    return records


def latest_village_entities(cache: dict[str, dict[str, Any]], own_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Choose the freshest complete representation of every own village."""
    result: dict[str, dict[str, Any]] = {}

    def offer(entity: dict[str, Any], data: dict[str, Any], source: str) -> None:
        village_id = str(data.get("villageId", ""))
        if village_id not in own_ids:
            return
        if not all(key in data for key in ("storage", "production", "storageCapacity", "supplyBuildings", "supplyTroops")):
            return
        updated_at = number(entity.get("updated_at")) or 0
        previous = result.get(village_id)
        if previous is None or updated_at >= (number(previous.get("updated_at")) or 0):
            result[village_id] = {"data": data, "updated_at": updated_at, "source": source}

    for village_id in own_ids:
        entity = cache.get(f"Village:{village_id}")
        if entity:
            offer(entity, data_of(entity), f"Village:{village_id}")
    collection = cache.get("Collection:Village:own")
    if collection:
        def visit(items: Any) -> None:
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict):
                    continue
                data = item.get("data", {})
                if str(item.get("name", "")).startswith("Village:") and isinstance(data, dict):
                    offer(collection, data, str(item.get("name")))
                if isinstance(data, dict):
                    visit(data.get("cache"))
        visit(data_of(collection).get("cache"))
    for name, entity in cache.items():
        if not name.startswith("Player:"):
            continue
        villages = data_of(entity).get("villages", [])
        if not isinstance(villages, list):
            continue
        for data in villages:
            if isinstance(data, dict):
                offer(entity, data, f"{name}.villages")
    return result


def complete_building_records(cache: dict[str, dict[str, Any]], village_id: str, grouped: dict[str, dict[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    collection = cache.get(f"Collection:Building:{village_id}")
    if not collection:
        raise ValueError("Chybí kolekce budov")
    data = data_of(collection)
    if integer(data.get("operation")) != 1:
        raise ValueError(f"Kolekce budov má neúplnou operaci {data.get('operation')}")
    members: set[str] = set()

    def visit(items: Any) -> None:
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", ""))
            if name.startswith("Building:"):
                members.add(name)
            nested = item.get("data")
            if isinstance(nested, dict):
                visit(nested.get("cache"))

    visit(data.get("cache"))
    records_by_name = grouped.get(village_id, {})
    missing = sorted(name for name in members if name not in records_by_name)
    if not members or missing:
        raise ValueError(f"Kolekce budov není úplná; chybí {len(missing)} entit")
    records: list[dict[str, Any]] = []
    for name in sorted(members):
        record = dict(records_by_name[name])
        record["_updated_at"] = number(cache.get(name, {}).get("updated_at"))
        records.append(record)
    return records


def building_effect(record: dict[str, Any], level: int) -> float | None:
    current = integer(record.get("lvl"))
    effects = record.get("effect")
    if current is None or not isinstance(effects, list):
        return None
    index = level - current
    if index < 0 or index >= len(effects):
        return None
    return number(effects[index])


def supply_at(record: dict[str, Any], level: int) -> float | None:
    values = record.get("upgradeSupplyUsageSums")
    if not isinstance(values, dict):
        return None
    return number(values.get(str(level), values.get(level)))


def upgrade_value(record: dict[str, Any], field: str, level: int) -> float | None:
    values = record.get(field)
    if not isinstance(values, dict):
        return None
    return number(values.get(str(level), values.get(level)))


def building_name(record: dict[str, Any]) -> str:
    building_type = integer(record.get("buildingType"))
    return FIELD_NAMES.get(building_type, f"Budova {building_type if building_type is not None else '?'}")


def latest_response(cache: dict[str, dict[str, Any]], controller: str, action: str, village_id: str | None = None, location_id: Any = None) -> dict[str, Any] | None:
    suffix = f":{controller}:{action}"
    matches: list[dict[str, Any]] = []
    for name, entity in cache.items():
        if not name.startswith("Response:") or not name.endswith(suffix):
            continue
        if village_id is not None and str(entity.get("params", {}).get("villageId")) != village_id:
            continue
        if location_id is not None and str(entity.get("params", {}).get("locationId")) != str(location_id):
            continue
        matches.append(entity)
    return max(matches, key=lambda entity: number(entity.get("updated_at")) or 0) if matches else None


def latest_settler_recruit_response(cache: dict[str, dict[str, Any]], village_id: str, location_id: Any, settler_unit_type: Any) -> dict[str, Any] | None:
    response = latest_response(cache, "building", "getrecruitlist", village_id, location_id)
    if response and isinstance(data_of(response).get("buildable"), dict) and str(settler_unit_type) in data_of(response)["buildable"]:
        return response
    candidates = []
    for name, entity in cache.items():
        if not name.startswith("Response:") or not name.endswith(":building:getrecruitlist"):
            continue
        if str(entity.get("params", {}).get("villageId")) != village_id:
            continue
        buildable = data_of(entity).get("buildable", {})
        if isinstance(buildable, dict) and str(settler_unit_type) in buildable:
            candidates.append(entity)
    return max(candidates, key=lambda entity: number(entity.get("updated_at")) or 0) if candidates else None


def hero_flat_production(cache: dict[str, dict[str, Any]], village_id: str, player_id: Any) -> dict[str, float]:
    result = {key: 0.0 for key in RESOURCE_KEYS}
    value_points = latest_response(cache, "hero", "getvaluepoints")
    value_data = data_of(value_points or {})
    single_value = number(value_data.get("resBonusSingle")) or 20
    all_value = number(value_data.get("resBonusAll"))
    for name, entity in cache.items():
        if not name.startswith("Hero:"):
            continue
        data = data_of(entity)
        if str(data.get("villageId")) != village_id or str(data.get("playerId")) != str(player_id):
            continue
        points = integer(data.get("resBonusPoints")) or 0
        resource_type = integer(data.get("resBonusType")) or 0
        if not points or data.get("isMoving") is True:
            continue
        if resource_type == 0:
            if all_value is None:
                raise ValueError("Produkce hrdiny pro všechny suroviny vyžaduje hero/getValuePoints")
            for key in RESOURCE_KEYS:
                result[key] += points * all_value
            continue
        resource = RESOURCE_TYPES.get(resource_type)
        if resource:
            result[resource] += points * single_value
    return result


class VillageSimulation:
    """Piecewise resource simulation using only observed building queue events."""

    def __init__(self, village_id: str, village_entity: dict[str, Any], buildings: list[dict[str, Any]], queue_entity: dict[str, Any], now: float, hero_flat: dict[str, float] | None = None):
        self.village_id = village_id
        self.village_entity = village_entity
        self.data = data_of(village_entity)
        self.buildings = {(integer(record.get("locationId"))): record for record in buildings}
        self.queue_data = data_of(queue_entity)
        self.updated_at = number(village_entity.get("updated_at")) or now
        storage = resource_map(self.data.get("storage"))
        production = resource_map(self.data.get("production"))
        capacities = resource_map(self.data.get("storageCapacity"))
        if storage is None or production is None or capacities is None:
            raise ValueError("Vesnice nemá úplné zásoby, produkci a kapacity")
        self.initial_storage = storage
        self.initial_capacities = capacities
        self.supply_buildings = number(self.data.get("supplyBuildings"))
        self.supply_troops = number(self.data.get("supplyTroops"))
        if self.supply_buildings is None or self.supply_troops is None:
            raise ValueError("Vesnice nemá úplnou spotřebu obilí")
        self.base = {key: 0.0 for key in RESOURCE_KEYS}
        for record in buildings:
            resource = RESOURCE_TYPES.get(integer(record.get("buildingType")))
            if not resource:
                continue
            effect = building_effect(record, integer(record.get("lvl")) or 0)
            if effect is None:
                raise ValueError(f"Chybí aktuální efekt budovy na pozici {record.get('locationId')}")
            self.base[resource] += effect
        self.flat_production = {key: 0.0 for key in RESOURCE_KEYS}
        if hero_flat:
            for key, value in hero_flat.items():
                if key in self.flat_production:
                    self.flat_production[key] = value
        self.percent_bonus: dict[str, float] = {}
        self.multipliers: dict[str, float] = {}
        for key in RESOURCE_KEYS:
            gross = production[key]
            if key == "crop":
                gross += self.supply_buildings + self.supply_troops
            field_gross = gross - self.flat_production[key]
            if self.base[key] <= 0:
                if abs(field_gross) > EPSILON:
                    raise ValueError(f"Produkci {RESOURCE_NAMES[key]} nelze přiřadit surovinovým polím")
                self.percent_bonus[key] = 0.0
                self.multipliers[key] = 1.0
            else:
                ratio = field_gross / self.base[key]
                if ratio <= 0 or not math.isfinite(ratio):
                    raise ValueError(f"Neplatný produkční poměr pro {RESOURCE_NAMES[key]}")
                self.percent_bonus[key] = ratio - 1
                self.multipliers[key] = ratio
        self.events = self._build_events(now)

    def _build_events(self, now: float) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        by_slot: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for queue_record in active_queue_records(self.queue_data, self.updated_at):
            slot = integer(queue_record.get("locationId"))
            if slot is None:
                raise ValueError("Fronta obsahuje budovu bez pozice")
            by_slot[slot].append(queue_record)
        for slot, queue_records in by_slot.items():
            record = self.buildings.get(slot)
            if record is None:
                raise ValueError(f"Fronta odkazuje na neznámou budovu na pozici {slot}")
            current = integer(record.get("lvl"))
            next_level = integer(record.get("lvlNext"))
            if current is None or next_level is None:
                raise ValueError(f"Fronta nemá úplné úrovně budovy na pozici {slot}")
            queue_records.sort(key=lambda item: (number(item.get("finished")) or 0, str(item.get("id", ""))))
            expected = next_level - current - 1
            if expected != len(queue_records):
                raise ValueError(f"Počet front na pozici {slot} neodpovídá lvlNext")
            previous_level = current
            for queue_record in queue_records:
                queued_level = previous_level + 1
                finished = number(queue_record.get("finished"))
                if finished is None:
                    raise ValueError(f"Fronta nemá čas dokončení na pozici {slot}")
                event: dict[str, Any] = {"time": finished, "slot": slot, "building_type": integer(record.get("buildingType"))}
                resource = RESOURCE_TYPES.get(event["building_type"])
                if resource:
                    old_effect = building_effect(record, previous_level)
                    new_effect = building_effect(record, queued_level)
                    if old_effect is None or new_effect is None:
                        raise ValueError(f"Chybí efekt stavěné budovy na pozici {slot}")
                    event["resource"] = resource
                    event["base_delta"] = new_effect - old_effect
                bonus_resource = BONUS_BUILDINGS.get(event["building_type"])
                if bonus_resource:
                    old_effect = building_effect(record, previous_level)
                    new_effect = building_effect(record, queued_level)
                    if old_effect is None or new_effect is None or 100 + old_effect <= 0:
                        raise ValueError(f"Chybí produkční bonus stavěné budovy na pozici {slot}")
                    event["resource"] = bonus_resource
                    event["percent_delta"] = (new_effect - old_effect) / 100
                old_supply = supply_at(record, previous_level)
                new_supply = supply_at(record, queued_level)
                if old_supply is None or new_supply is None:
                    raise ValueError(f"Chybí údržba stavěné budovy na pozici {slot}")
                event["supply_delta"] = new_supply - old_supply
                if event["building_type"] in {10, 11}:
                    capacity = building_effect(record, queued_level)
                    if capacity is None:
                        raise ValueError(f"Chybí budoucí kapacita skladu na pozici {slot}")
                    event["capacity"] = capacity
                    event["capacity_resource"] = "crop" if event["building_type"] == 11 else "other"
                events.append(event)
                previous_level = queued_level
        events.sort(key=lambda item: (item["time"], item["slot"] or 0))
        return events

    def initial_gross(self, key: str) -> float:
        return self.base[key] * (1 + self.percent_bonus[key]) + self.flat_production[key]

    def state(self, target_time: float, now: float) -> dict[str, Any]:
        target_time = max(target_time, self.updated_at)
        base = dict(self.base)
        percent_bonus = dict(self.percent_bonus)
        capacities = dict(self.initial_capacities)
        storage = dict(self.initial_storage)
        supply_buildings = self.supply_buildings
        current = self.updated_at

        def rates() -> dict[str, float]:
            result = {key: base[key] * (1 + percent_bonus[key]) + self.flat_production[key] for key in RESOURCE_KEYS}
            result["crop"] -= supply_buildings + self.supply_troops
            return result

        def advance(end: float) -> None:
            nonlocal storage
            if end <= current:
                return
            current_rates = rates()
            for key in RESOURCE_KEYS:
                amount = storage[key] + current_rates[key] * (end - current) / 3600
                storage[key] = min(capacities[key], max(0.0, amount))

        for event in self.events:
            event_time = event["time"]
            if event_time < current or event_time > target_time:
                continue
            advance(event_time)
            current = event_time
            resource = event.get("resource")
            if resource and "base_delta" in event:
                base[resource] += event["base_delta"]
            if resource and "percent_delta" in event:
                percent_bonus[resource] += event["percent_delta"]
            supply_buildings += event.get("supply_delta", 0.0)
            if "capacity" in event:
                if event["capacity_resource"] == "crop":
                    capacities["crop"] = event["capacity"]
                else:
                    for key in ("wood", "clay", "iron"):
                        capacities[key] = event["capacity"]
            advance(event_time)
        advance(target_time)
        return {
            "time": target_time,
            "storage": storage,
            "capacities": capacities,
            "rates": rates(),
            "base": base,
            "multipliers": {key: 1 + percent_bonus[key] for key in RESOURCE_KEYS},
            "percent_bonus": percent_bonus,
            "supply_buildings": supply_buildings,
        }

    def queue_ready(self, queue_type: int, now: float) -> float | None:
        free_slots = self.queue_data.get("freeSlots")
        if not isinstance(free_slots, dict):
            return None
        free = number(free_slots.get(str(queue_type)))
        if free is None:
            return None
        if free > 0:
            return now
        relevant = [number(record.get("finished")) for record in active_queue_records(self.queue_data, now)
                    if integer(queue_record_type(record)) == queue_type]
        relevant = [value for value in relevant if value is not None]
        return max(relevant, default=now)


def queue_record_type(record: dict[str, Any]) -> int | None:
    return integer(record.get("queueType"))


def costs_affordable(state: dict[str, Any], costs: dict[str, float]) -> bool:
    return all(
        costs[key] <= state["capacities"][key] + EPSILON
        and costs[key] <= state["storage"][key] + EPSILON
        for key in RESOURCE_KEYS
    )


def earliest_affordable(simulation: VillageSimulation, costs: dict[str, float], queue_ready: float, now: float) -> tuple[float | None, str | None]:
    """Find the first feasible payment across piecewise-constant intervals.

    Negative production is supported: an interval is feasible only if the last
    resource reaches its price before any other affordable resource falls below
    its own price. This avoids both optimistic extrapolation and false blocks
    caused by a global monotonicity assumption.
    """
    start = max(now, queue_ready, simulation.updated_at)
    initial = simulation.state(start, now)
    if costs_affordable(initial, costs):
        return start, None
    horizon = start + 366 * 24 * 3600
    boundaries = sorted({event["time"] for event in simulation.events if start < event["time"] < horizon})
    boundaries.append(horizon)
    interval_start = start
    for boundary in boundaries:
        state = simulation.state(interval_start, now)
        required_time = interval_start
        possible = True
        for key in RESOURCE_KEYS:
            cost = costs[key]
            if cost > state["capacities"][key] + EPSILON:
                possible = False
                break
            deficit = cost - state["storage"][key]
            if deficit <= EPSILON:
                continue
            rate = state["rates"][key]
            if rate <= EPSILON:
                possible = False
                break
            required_time = max(required_time, interval_start + deficit / rate * 3600)
        if possible and required_time <= boundary + EPSILON:
            payment_state = simulation.state(required_time, now)
            if costs_affordable(payment_state, costs):
                return required_time, None
        interval_start = boundary
    final_state = simulation.state(horizon, now)
    capacity_failure = next((key for key in RESOURCE_KEYS if costs[key] > final_state["capacities"][key] + EPSILON), None)
    if capacity_failure:
        return None, f"Cena vyžaduje větší kapacitu pro {RESOURCE_NAMES[capacity_failure]}."
    return None, "Suroviny nelze v ročním horizontu naspořit vlastní produkcí bez dalších akcí nebo transportu."


def settlers_snapshot(cache: dict[str, dict[str, Any]], village_id: str, player_id: Any, tribe_id: Any, now: float) -> dict[str, Any]:
    tribe = integer(tribe_id)
    settler_unit_type = tribe * 10 if tribe in {1, 2, 3} else None
    stationary = cache.get(f"Collection:Troops:stationary:{village_id}")
    members: set[str] = set()
    troops_complete = stationary is not None and integer(data_of(stationary).get("operation")) == 1
    if troops_complete:
        def visit(items: Any) -> None:
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                return
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name", ""))
                if name.startswith("Troops:"):
                    members.add(name)
                nested = item.get("data")
                if isinstance(nested, dict):
                    visit(nested.get("cache"))
        visit(data_of(stationary).get("cache"))
    ready = 0
    member_times: list[float] = []
    for name in members:
        entity = cache.get(name)
        if not entity:
            troops_complete = False
            continue
        data = data_of(entity)
        member_time = number(entity.get("updated_at"))
        if member_time is not None:
            member_times.append(member_time)
        if str(data.get("villageId")) != village_id or str(data.get("playerId")) != str(player_id) or data.get("status") != "home":
            continue
        units = data.get("units", {})
        if isinstance(units, dict):
            ready += integer(units.get("10")) or 0
    training = 0
    finish_times: list[float] = []
    completion_times: list[float] = []
    completion_complete = True
    queue_entity = cache.get(f"UnitQueue:{village_id}")
    queue_data = data_of(queue_entity or {})
    building_types = queue_data.get("buildingTypes", {})
    if isinstance(building_types, dict):
        for records in building_types.values():
            if not isinstance(records, list):
                continue
            for record in records:
                if not isinstance(record, dict) or integer(record.get("unitType")) != settler_unit_type:
                    continue
                finished = number(record.get("timeFinishedLast"))
                if finished is None or finished <= now:
                    continue
                training += integer(record.get("count")) or 0
                finish_times.append(finished)
                count = integer(record.get("count")) or 0
                next_time = number(record.get("timeFinishedNext"))
                duration = number(record.get("durationPerUnit"))
                if next_time is None or duration is None:
                    completion_complete = False
                else:
                    completion_times.extend(next_time + index * duration for index in range(count))
    return {
        "settlers_ready": ready,
        "settlers_in_training": training,
        "settlers_training_finish": max(finish_times) if finish_times else None,
        "settler_completion_times": sorted(time for time in completion_times if time > now),
        "settler_unit_type": settler_unit_type,
        "settlers_data_complete": bool(troops_complete and queue_entity and settler_unit_type and completion_complete),
        "source_times": {
            "stationary_troops": number(stationary.get("updated_at")) if stationary else None,
            "troop_entities": (min(member_times) if member_times and len(member_times) == len(members) else (number(stationary.get("updated_at")) if not members and stationary else None)),
            "unit_queue": number(queue_entity.get("updated_at")) if queue_entity else None,
        },
    }


def detect_economy_speed(grouped: dict[str, dict[str, dict[str, Any]]]) -> float | None:
    ratios: set[float] = set()
    for records in grouped.values():
        for record in records.values():
            building_type = integer(record.get("buildingType"))
            level = integer(record.get("lvl"))
            if building_type not in RESOURCE_TYPES or level is None or not 1 <= level <= len(BASE_PRODUCTION_X1):
                continue
            effect = building_effect(record, level)
            if effect is None:
                continue
            ratio = effect / BASE_PRODUCTION_X1[level - 1]
            speed = next((candidate for candidate in (1, 2, 3, 5) if abs(ratio - candidate) < 1e-9), None)
            if speed is None:
                return None
            ratios.add(float(speed))
    return ratios.pop() if len(ratios) == 1 else None


def account_culture_snapshot(village_entities: dict[str, dict[str, Any]], economy_speed: float | None, now: float, expected_village_count: int) -> dict[str, Any]:
    total = 0.0
    production = 0.0
    complete = economy_speed == 1 and len(village_entities) == expected_village_count and expected_village_count > 0
    for entity in village_entities.values():
        data = data_of(entity)
        points = number(data.get("culturePoints"))
        daily = number(data.get("culturePointProduction"))
        updated_at = number(entity.get("updated_at"))
        if points is None or daily is None or updated_at is None:
            complete = False
            continue
        total += points + daily * max(0.0, now - updated_at) / 86400
        production += daily
    village_count = expected_village_count
    required = CP_THRESHOLDS_X1[village_count] if complete and 0 < village_count < len(CP_THRESHOLDS_X1) else None
    ready_time = None
    if required is not None:
        if total >= required - EPSILON:
            ready_time = now
        elif production > EPSILON:
            ready_time = now + (required - total) / production * 86400
    return {
        "speed": economy_speed,
        "sources_latest_updated_at": max((number(entity.get("updated_at")) or 0 for entity in village_entities.values()), default=0),
        "account_culture_points": total,
        "account_culture_production": production,
        "required_culture_points": required,
        "culture_ready_time": ready_time,
        "source": "Oficiální ×1 CP tabulka" if required is not None else "CP práh pro tuto rychlost není ověřen",
    }


def apply_cp_data_response(cache: dict[str, dict[str, Any]], culture: dict[str, Any], own_village_count: int, now: float) -> None:
    entity = latest_response(cache, "building", "getcpdata")
    if not entity:
        return
    data = data_of(entity)
    slots_data = data.get("expansionSlots", {})
    if not isinstance(slots_data, dict):
        return
    reported_villages = integer(slots_data.get("numberOfVillages"))
    if reported_villages is not None and reported_villages != own_village_count:
        return
    produced = number(slots_data.get("producedCulturePoints"))
    slots = slots_data.get("slots", [])
    required = None
    if isinstance(slots, list):
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            required_flag = number(slot.get("required")) or 0
            threshold = number(slot.get("culturePoints"))
            if required_flag > 0 and threshold is not None:
                required = threshold
                break
    updated_at = number(entity.get("updated_at"))
    if produced is None or required is None or updated_at is None:
        return
    if updated_at + 2 < culture.get("sources_latest_updated_at", 0):
        return
    total = produced + culture["account_culture_production"] * max(0.0, now - updated_at) / 86400
    culture["account_culture_points"] = total
    culture["required_culture_points"] = required
    culture["cp_data_updated_at"] = updated_at
    culture["source"] = "building/getCpData"
    if total >= required - EPSILON:
        culture["culture_ready_time"] = now
    elif culture["account_culture_production"] > EPSILON:
        culture["culture_ready_time"] = now + (required - total) / culture["account_culture_production"] * 86400
    else:
        culture["culture_ready_time"] = None


def expansion_snapshot(village_id: str, entity: dict[str, Any], buildings: Iterable[dict[str, Any]], culture: dict[str, Any]) -> dict[str, Any]:
    data = data_of(entity)
    residence = next((record for record in buildings if integer(record.get("buildingType")) in {25, 26}), None)
    used = integer(data.get("usedControlPoints"))
    available = integer(data.get("availableControlPoints"))
    return {
        "village_id": village_id,
        "culture_points": number(data.get("culturePoints")),
        "culture_production": number(data.get("culturePointProduction")),
        "used_control_points": used,
        "available_control_points": available,
        "free_control_points": available - used if available is not None and used is not None else None,
        "celebration_type": integer(data.get("celebrationType")),
        "celebration_end": number(data.get("celebrationEnd")),
        "residence_level": integer(residence.get("lvl")) if residence else 0,
        "residence_type": integer(residence.get("buildingType")) if residence else None,
        "residence_location": integer(residence.get("locationId")) if residence else None,
        **culture,
        "required_settlers": 3,
        "status": "missing_requirements",
        "reason": "Chybí úplné expanzní údaje.",
    }


def finalize_expansion(data: dict[str, Any], now: float) -> None:
    ready = data.get("settlers_ready")
    training = data.get("settlers_in_training")
    free_control_points = data.get("free_control_points")
    if ready is None or training is None or free_control_points is None or not data.get("settlers_data_complete"):
        data["status"] = "missing_requirements"
        data["reason"] = "Chybí úplný stav kontrolních bodů nebo osadníků."
        return
    data["settlers_needed"] = max(0, 3 - ready - training)
    completion_times = data.get("settler_completion_times", [])
    if ready >= 3:
        data["settlers_ready_time"] = now
    else:
        needed_from_training = 3 - ready
        data["settlers_ready_time"] = completion_times[needed_from_training - 1] if len(completion_times) >= needed_from_training else None
    culture_ready = data.get("culture_ready_time")
    if ready + training < 3 and free_control_points < data["settlers_needed"]:
        data["status"] = "no_slot"
        data["reason"] = "Rezidence/palác nemá dost kontrolních bodů pro dovycvičení osadníků."
    elif ready + training < 3:
        data["status"] = "missing_settlers"
        data["reason"] = f"Ke třem osadníkům chybí {data['settlers_needed']}."
    elif data["settlers_ready_time"] is None or culture_ready is None:
        data["status"] = "missing_requirements"
        data["reason"] = "Není znám ověřený CP práh nebo dokončení výcviku."
    else:
        data["earliest_send_time"] = max(data["settlers_ready_time"], culture_ready)
        data["status"] = "ready_to_send" if data["earliest_send_time"] <= now + 0.5 else "waiting"
        data["reason"] = "Čas založení závisí na zvoleném cíli a době cesty; zde je pouze nejdřívější odeslání."


def apply_recruit_data(cache: dict[str, dict[str, Any]], village_id: str, data: dict[str, Any], simulation: VillageSimulation, now: float) -> None:
    if data.get("status") != "missing_settlers":
        return
    response = latest_settler_recruit_response(cache, village_id, data.get("residence_location"), data.get("settler_unit_type"))
    if not response:
        return
    data["recruit_updated_at"] = number(response.get("updated_at"))
    if data["recruit_updated_at"] is None or data["recruit_updated_at"] + 2 < simulation.updated_at:
        return
    unit_type = data.get("settler_unit_type")
    buildable = data_of(response).get("buildable", {})
    if not isinstance(buildable, dict):
        return
    record = buildable.get(str(unit_type))
    if not isinstance(record, dict):
        return
    costs = resource_map(record.get("costs"))
    needed = integer(data.get("settlers_needed")) or 0
    if costs and needed > 0:
        total_cost = {key: costs[key] * needed for key in RESOURCE_KEYS}
        data["settler_training_costs"] = total_cost
        data["settler_cost_source"] = "building/getRecruitList"
        training_start, training_failure = earliest_affordable(simulation, total_cost, now, now)
        data["settler_training_start"] = training_start
        data["settler_training_start_reason"] = training_failure
        if training_start is None:
            return
    duration = number(record.get("time"))
    if duration is None or needed <= 0 or not data.get("settler_training_start"):
        return
    existing_completion = data.get("settler_completion_times", [])
    last_queued = max(existing_completion) if existing_completion else None
    training_start = data["settler_training_start"]
    begins = max(training_start, last_queued) if last_queued is not None else training_start
    data["additional_settlers_finish"] = begins + duration * needed
    data["settler_training_duration_per_unit"] = duration
    data["settlers_ready_time"] = data["additional_settlers_finish"]
    if data.get("culture_ready_time") is not None:
        data["earliest_send_time"] = max(data["settlers_ready_time"], data["culture_ready_time"])
        data["status"] = "ready_to_send" if data["earliest_send_time"] <= now + 0.5 else "waiting"


def military_recommendations(cache: dict[str, dict[str, Any]], village_id: str, simulation: VillageSimulation, now: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    items: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for slot, record in simulation.buildings.items():
        building_type = integer(record.get("buildingType"))
        if building_type not in MILITARY_BUILDINGS:
            continue
        current = integer(record.get("lvl"))
        target = integer(record.get("lvlNext"))
        if current is None or target is None or target <= current or record.get("isMaxLvl") is True:
            continue
        baseline = target - 1
        actual_effect = building_effect(record, current)
        baseline_effect = building_effect(record, baseline)
        target_effect = building_effect(record, target)
        costs_container = record.get("nextUpgradeCosts", {})
        costs = resource_map(costs_container.get(str(target))) if isinstance(costs_container, dict) else None
        build_seconds = upgrade_value(record, "nextUpgradeTimes", target)
        base = {
            "village_id": village_id, "village_name": str(simulation.data.get("name", village_id)),
            "slot": slot, "building_type": building_type, "building_name": MILITARY_BUILDINGS[building_type],
            "current_level": current, "queued_level": baseline, "target_level": target,
        }
        response = latest_response(cache, "building", "getrecruitlist", village_id, slot)
        response_time = number(response.get("updated_at")) if response else None
        building_time = number(record.get("_updated_at"))
        if response and (response_time is None or (building_time is not None and response_time + 2 < building_time)):
            response = None
        buildable = data_of(response or {}).get("buildable", {}) if response else {}
        if actual_effect is None or baseline_effect is None or target_effect is None or actual_effect <= 0 or baseline_effect <= 0 or target_effect <= 0 or costs is None or build_seconds is None or not isinstance(buildable, dict) or not buildable:
            missing.append({**base, "reason": "Chybí přímý efekt budovy, cena nebo getRecruitList s dobou výcviku."})
            continue
        queue_ready = simulation.queue_ready(1, now)
        if queue_ready is None:
            blocked.append({**base, "reason": "Chybí přesná stavební fronta."})
            continue
        start, failure = earliest_affordable(simulation, costs, queue_ready, now)
        if start is None:
            blocked.append({**base, "reason": failure})
            continue
        best: dict[str, Any] | None = None
        for unit_type, unit in buildable.items():
            if not isinstance(unit, dict):
                continue
            unit_time = number(unit.get("time"))
            if unit_time is None or unit_time <= 0:
                continue
            baseline_time = unit_time * baseline_effect / actual_effect
            upgraded_time = unit_time * target_effect / actual_effect
            current_daily = 86400 / baseline_time
            upgraded_daily = 86400 / upgraded_time
            candidate = {
                **base, "unit_type": integer(unit_type) or 0,
                "actual_unit_time": unit_time, "current_unit_time": baseline_time, "upgraded_unit_time": upgraded_time,
                "current_units_per_day": current_daily, "upgraded_units_per_day": upgraded_daily,
                "units_per_day_gain": upgraded_daily - current_daily,
                "speedup_percent": (baseline_effect / target_effect - 1) * 100,
            }
            if best is None or candidate["units_per_day_gain"] > best["units_per_day_gain"]:
                best = candidate
        if best is None:
            missing.append({**base, "reason": "getRecruitList neobsahuje použitelnou dobu výcviku."})
            continue
        best.update({
            "costs": {key: int(round(costs[key])) for key in RESOURCE_KEYS},
            "build_seconds": int(round(build_seconds)), "start_time": start,
            "finish_time": start + build_seconds,
        })
        items.append(best)
    items.sort(key=lambda item: (-item["units_per_day_gain"], item["finish_time"], item["village_name"], item["slot"]))
    return items, missing, blocked


def build_optimizer(cache: dict[str, dict[str, Any]], now: float) -> dict[str, Any]:
    own_ids = own_village_ids(cache)
    village_entities = latest_village_entities(cache, own_ids)
    grouped: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for name, entity in cache.items():
        if not name.startswith("Building:"):
            continue
        data = data_of(entity)
        village_id = str(data.get("villageId", ""))
        if village_id:
            grouped[village_id][name] = data
    simulations: dict[str, VillageSimulation] = {}
    issues: list[str] = []
    data_sources: dict[str, Any] = {}
    stale_sources: list[dict[str, Any]] = []
    for village_id in sorted(own_ids):
        entity = village_entities.get(village_id)
        if not entity:
            issues.append("Chybí úplná entita alespoň jedné vlastní vesnice.")
            continue
        try:
            buildings = complete_building_records(cache, village_id, grouped)
            simulations[village_id] = VillageSimulation(
                village_id, entity, buildings, cache.get(f"BuildingQueue:{village_id}", {}), now,
                hero_flat_production(cache, village_id, entity.get("data", {}).get("playerId")),
            )
            building_times = [record.get("_updated_at") for record in buildings if record.get("_updated_at") is not None]
            source_times = {
                "village": number(entity.get("updated_at")),
                "buildings": min(building_times) if len(building_times) == len(buildings) else None,
                "building_queue": number(cache.get(f"BuildingQueue:{village_id}", {}).get("updated_at")),
            }
            data_sources[village_id] = {"village": entity.get("source"), "updated_at": entity.get("updated_at"), "building_count": len(buildings), "source_times": source_times}
            for source_name, updated_at in source_times.items():
                if updated_at is None or now - updated_at > 900:
                    stale_sources.append({"village_id": village_id, "source": source_name, "updated_at": updated_at})
        except ValueError as error:
            issues.append(f"{village_id}: {error}")
    account_gross = {key: 0.0 for key in RESOURCE_KEYS}
    for simulation in simulations.values():
        projected = simulation.state(now, now)
        for key in RESOURCE_KEYS:
            account_gross[key] += projected["base"][key] * projected["multipliers"][key] + simulation.flat_production[key]
    culture = account_culture_snapshot(village_entities, detect_economy_speed(grouped), now, len(own_ids))
    apply_cp_data_response(cache, culture, len(own_ids), now)
    roi_complete = bool(own_ids) and set(simulations) == own_ids
    if not roi_complete:
        account_gross = {key: None for key in RESOURCE_KEYS}
    candidates: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    expansion: list[dict[str, Any]] = []
    military: list[dict[str, Any]] = []
    military_missing: list[dict[str, Any]] = []
    military_blocked: list[dict[str, Any]] = []
    for village_id, simulation in simulations.items():
        village_name = str(simulation.data.get("name", f"Vesnice {village_id}"))
        expansion_data = expansion_snapshot(village_id, simulation.village_entity, simulation.buildings.values(), culture)
        expansion_data.update(settlers_snapshot(cache, village_id, simulation.data.get("playerId"), simulation.data.get("tribeId"), now))
        finalize_expansion(expansion_data, now)
        if expansion_data["status"] == "missing_settlers" and expansion_data.get("free_control_points", 0) >= expansion_data.get("settlers_needed", 0):
            tribe = integer(simulation.data.get("tribeId"))
            unit_cost = SETTLER_COSTS.get(tribe)
            needed = expansion_data["settlers_needed"]
            if unit_cost and needed > 0:
                total_cost = {key: unit_cost[key] * needed for key in RESOURCE_KEYS}
                training_start, training_failure = earliest_affordable(simulation, total_cost, now, now)
                expansion_data["settler_training_costs"] = total_cost
                expansion_data["settler_training_start"] = training_start
                expansion_data["settler_training_start_reason"] = training_failure
        apply_recruit_data(cache, village_id, expansion_data, simulation, now)
        expansion_times = dict(expansion_data.get("source_times", {}))
        expansion_times["cp_data"] = expansion_data.get("cp_data_updated_at")
        expansion_times["recruit_data"] = expansion_data.get("recruit_updated_at")
        for source_name, updated_at in expansion_times.items():
            if updated_at is not None and now - updated_at > 900:
                stale_sources.append({"village_id": village_id, "source": source_name, "updated_at": updated_at})
        expansion.append({"village_name": village_name, **expansion_data})
        military_items, military_missing_items, military_blocked_items = military_recommendations(cache, village_id, simulation, now)
        military.extend(military_items)
        military_missing.extend(military_missing_items)
        military_blocked.extend(military_blocked_items)
        for slot, record in sorted(simulation.buildings.items(), key=lambda item: item[0] or 0):
            building_type = integer(record.get("buildingType"))
            resource = RESOURCE_TYPES.get(building_type)
            current = integer(record.get("lvl"))
            target = integer(record.get("lvlNext"))
            if not resource or current is None or target is None or target <= current or record.get("isMaxLvl") is True:
                continue
            baseline = target - 1
            base_before = building_effect(record, baseline)
            base_after = building_effect(record, target)
            costs = resource_map(record.get("nextUpgradeCosts", {}).get(str(target))) if isinstance(record.get("nextUpgradeCosts"), dict) else None
            build_seconds = upgrade_value(record, "nextUpgradeTimes", target)
            if base_before is None or base_after is None or costs is None or build_seconds is None:
                blocked.append({"village_id": village_id, "village_name": village_name, "slot": slot,
                                "building_name": building_name(record), "target_level": target,
                                "reason": "Chybí přímá herní data o efektu, ceně nebo době další úrovně."})
                continue
            base: dict[str, Any] = {
                "village_id": village_id, "village_name": village_name, "slot": slot,
                "building_type": building_type, "building_name": building_name(record),
                "current_level": current, "queued_level": baseline, "target_level": target,
                "resource": resource, "costs": {key: int(round(costs[key])) for key in RESOURCE_KEYS},
                "build_seconds": int(round(build_seconds)), "base_delta": base_after - base_before,
            }
            if base_after <= base_before:
                continue
            if not roi_complete:
                blocked.append({**base, "reason": "Účetní ROI nelze spočítat z neúplné produkce všech vlastních vesnic."})
                continue
            queue_type = 2
            queue_ready = simulation.queue_ready(queue_type, now)
            if queue_ready is None:
                blocked.append({**base, "reason": "Chybí přesný stav stavební fronty."})
                continue
            start, failure = earliest_affordable(simulation, costs, queue_ready, now)
            if start is None:
                blocked.append({**base, "reason": failure or "Neznámé omezení"})
                continue
            finish = start + build_seconds
            completion_state = simulation.state(finish, now)
            multiplier = completion_state["multipliers"][resource]
            gross_delta = (base_after - base_before) * multiplier
            supply_before = supply_at(record, baseline)
            supply_after = supply_at(record, target)
            if resource == "crop" and (supply_before is None or supply_after is None):
                blocked.append({**base, "reason": "Chybí přesná údržba další úrovně obilného pole."})
                continue
            supply_delta = (supply_after - supply_before) if supply_before is not None and supply_after is not None else 0.0
            net_delta = gross_delta - (supply_delta if resource == "crop" else 0.0)
            if net_delta <= EPSILON:
                blocked.append({**base, "reason": "Čistý přírůstek produkce po odečtení údržby není kladný."})
                continue
            if any(costs[key] > 0 and account_gross[key] <= EPSILON for key in RESOURCE_KEYS):
                blocked.append({**base, "reason": "Cenu nelze převést na produkční čas bez kladné produkce účtu."})
                continue
            weighted_cost_hours = sum(costs[key] / account_gross[key] for key in RESOURCE_KEYS if costs[key] > 0)
            payback_seconds = weighted_cost_hours * account_gross[resource] / net_delta * 3600
            candidates.append({
                **base, "start_time": start, "finish_time": finish,
                "bonus_multiplier": multiplier, "gross_delta": gross_delta,
                "supply_delta": supply_delta, "production_delta": net_delta,
                "weighted_cost_hours": weighted_cost_hours, "payback_seconds": payback_seconds,
                "score_seconds": finish - now + payback_seconds,
                "status": "calculated",
            })
    candidates.sort(key=lambda item: (item["score_seconds"], item["payback_seconds"], item["village_name"].casefold(), item["slot"]))
    next_by_village: dict[str, dict[str, Any]] = {}
    for item in sorted(candidates, key=lambda candidate: (
        0 if candidate["start_time"] <= now + 0.5 else 1,
        candidate["score_seconds"], candidate["payback_seconds"],
        candidate["village_name"].casefold(), candidate["slot"],
    )):
        next_by_village.setdefault(item["village_id"], item)
    next_recommendations = sorted(next_by_village.values(), key=lambda item: (
        0 if item["start_time"] <= now + 0.5 else 1,
        item["score_seconds"], item["village_name"].casefold(), item["slot"],
    ))
    expansion.sort(key=lambda item: item["village_name"].casefold())
    military.sort(key=lambda item: (-item["units_per_day_gain"], item["finish_time"], item["village_name"], item["slot"]))
    village_statuses: list[dict[str, Any]] = []
    for village_id in sorted(own_ids):
        if village_id in next_by_village:
            continue
        entity = village_entities.get(village_id, {})
        village_name = str(data_of(entity).get("name", f"Vesnice {village_id}"))
        reasons = list(dict.fromkeys(item["reason"] for item in blocked if item.get("village_id") == village_id and item.get("reason")))
        village_issues = [issue for issue in issues if issue.startswith(f"{village_id}:")]
        if reasons:
            status, reason = "blocked", reasons[0]
        elif village_issues:
            status, reason = "insufficient_data", village_issues[0]
        elif village_id not in simulations:
            status, reason = "insufficient_data", "Chybí úplná nebo čerstvá data vesnice."
        else:
            status, reason = "no_candidates", "Všechny podporované budovy jsou na maximu nebo nemají kladný čistý přínos."
        village_statuses.append({"village_id": village_id, "village_name": village_name, "status": status, "reason": reason})
    snapshot_sha256 = hashlib.sha256(
        json.dumps(cache, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    return {
        "version": 2,
        "snapshot_sha256": snapshot_sha256,
        "ruleset": {
            "id": "live-entities+official-x1-2026-11-26",
            "production_source": "https://tk-kb.kingdoms.com/main.js",
            "production_sha256": "b77b6745f0dc1cf2d18bd7e8b42b1239ef06b29c425b8b79b44d4e124ccffe69",
            "culture_source": "https://support.kingdoms.com/en/articles/23-culture-points",
            "settling_source": "https://support.kingdoms.com/en/articles/24-settling-new-villages",
        },
        "generated_at": now,
        "status": "calculated" if candidates else "insufficient_data",
        "source": "Přímé entity Village, Building a BuildingQueue ze hry",
        "method": "Cena každé suroviny je převedena na hodiny aktuální hrubé produkce účtu. Návratnost začíná po dokončení a používá čistý přírůstek produkce včetně aktuálních bonusů a údržby.",
        "limitations": [
            "Nevstupují sem útoky, krádeže, prémiové akce, NPC směna ani ručně zadané transporty.",
            "Expanze ukazuje nejdřívější odeslání osadníků; přesný čas založení vyžaduje zvolené cílové pole a dobu cesty.",
            "Budoucí změny údržby z už zařazených vojenských front nejsou součástí této ekonomické verze.",
            "Vojenská rychlost výcviku je samostatná metrika kusů za den; nezohledňuje cenu a údržbu jednotek ani suroviny potřebné na nepřetržitý výcvik.",
        ],
        "account_gross_production": account_gross,
        "roi_complete": roi_complete,
        "recommendations": candidates,
        "next_recommendations": next_recommendations,
        "village_statuses": village_statuses,
        "blocked": blocked[:30],
        "expansion": expansion,
        "culture": culture,
        "military": military,
        "military_missing_data": military_missing,
        "military_blocked": military_blocked,
        "issues": issues,
        "data_sources": data_sources,
        "stale": bool(stale_sources),
        "stale_sources": stale_sources,
        "candidate_count": len(candidates),
    }


def optimizer_from_state(cache: dict[str, dict[str, Any]], now: float) -> dict[str, Any]:
    """Deep-copy the public result so callers cannot mutate cached entities."""
    return copy.deepcopy(build_optimizer(cache, now))
