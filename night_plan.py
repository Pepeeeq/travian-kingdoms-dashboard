"""Overnight ("night plan") calculations from live Travian Kingdoms cache entities.

The module is deliberately read-only: it only computes recommendations for what
to do before going to sleep, what will happen automatically overnight, and what
to do after waking up. It never talks to the game and never changes state.

All numbers come from the latest direct game snapshot (Village, Building and
BuildingQueue entities). Missing or incomplete data is reported as an issue
instead of being replaced with invented values.
"""
from __future__ import annotations

import bisect
import copy
import math
import re
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any

from optimizer import (
    BONUS_BUILDINGS,
    EPSILON,
    RESOURCE_KEYS,
    RESOURCE_NAMES,
    RESOURCE_TYPES,
    VillageSimulation,
    building_effect,
    complete_building_records,
    data_of,
    hero_flat_production,
    integer,
    latest_village_entities,
    number,
    optimizer_from_state,
    own_village_ids,
    resource_map,
    supply_at,
)
from transport import coordinates, merchant_data, travel_seconds

MAX_HORIZON_SECONDS = 24 * 3600
MIN_HORIZON_SECONDS = 60
WAKE_PATTERN = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

# Same official Czech names as server.BUILDING_NAMES (verified by a regression test).
BUILDING_NAMES = {
    1: "Dřevorubec", 2: "Hliněný důl", 3: "Železný důl", 4: "Obilné pole",
    5: "Pila", 6: "Cihelna", 7: "Slévárna", 8: "Mlýn", 9: "Pekárna",
    10: "Sklad surovin", 11: "Sýpka", 13: "Zbrojnice", 14: "Turnajové hřiště",
    15: "Hlavní budova", 16: "Shromaždiště", 17: "Tržiště",
    18: "Ambasáda", 19: "Kasárny", 20: "Stáje", 21: "Dílna",
    22: "Akademie", 23: "Úkryt", 24: "Radnice", 25: "Rezidence",
    26: "Palác", 27: "Pokladnice", 28: "Obchodní kancelář",
    29: "Velké kasárny", 30: "Velké stáje", 31: "Městská zeď",
    32: "Zemní hráz", 33: "Palisáda", 34: "Kameník", 35: "Pivovar",
    36: "Pasti", 38: "Velký sklad", 39: "Velká sýpka",
    40: "Div světa", 41: "Koňské napajedlo", 42: "Vodní příkop",
    43: "Natarská zeď", 44: "Čajovna",
}

RESOURCE_ALIASES = {
    "wood": {"wood", "lumber", "timber", "drevo"},
    "clay": {"clay", "hlina"},
    "iron": {"iron", "zelezo"},
    "crop": {"crop", "grain", "wheat", "obili"},
}

LIMITATIONS = [
    "Plán je pasivní doporučení. Všechny stavby a zásilky je nutné provést ručně ve hře před spaním.",
    "Vychází z posledního nahraného snapshotu. Útoky, loupeže, obchod s cizími hráči, ruční změny a změny po snapshotu nejsou modelované.",
    "Přetečení se počítá po kapacitu skladu a sýpky včetně naplánovaných dokončení staveb ve stavební frontě.",
    "Vyčkávací smyčka je modelována jako automatický start po uvolnění fronty a dosažení ceny. Pokud ve hře neběží, skutečný start se může posunout.",
    "Příchozí zásilky rozpoznané ve hře jsou přičteny v čase příjezdu. Již odeslané zásilky jsou v aktuálních zásobách už odečtené.",
    "Přepravy mají za cíl minimalizovat přetečení a zabránit vyčerpání obilí; nejde o důkaz globálně optimálního plánu.",
    "Neznámé hodnoty se nedoplňují odhady. Při neúplných datech je plán označen jako neúplný.",
]

SEVERITY_ORDER = {"critical": 0, "warning": 1, "action": 2, "info": 3}


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _finite_time(value: Any) -> float | None:
    result = number(value)
    if result is None or result <= 0:
        return None
    if result > 100_000_000_000:
        result /= 1000.0
    return result


def _pick(data: Any, *keys: str) -> Any:
    if not isinstance(data, dict):
        return None
    for key in keys:
        if key in data:
            return data[key]
    return None


def _r0(value: float) -> int:
    return int(round(float(value)))


def _r1(value: float) -> float:
    return round(float(value), 1)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _clock(value: float) -> str:
    return datetime.fromtimestamp(value).strftime("%H:%M")


def _day_clock(value: float, reference: float) -> str:
    moment = datetime.fromtimestamp(value)
    base = datetime.fromtimestamp(reference)
    if moment.date() == base.date():
        return moment.strftime("%H:%M")
    if moment.date() == (base + timedelta(days=1)).date():
        return "zítra " + moment.strftime("%H:%M")
    return moment.strftime("%d.%m. %H:%M")


def resolve_wake_time(now: float, wake_text: str) -> float:
    """Resolve HH:MM (local time) to the next occurrence strictly after now."""
    if not isinstance(wake_text, str):
        raise ValueError("Zadej čas probuzení ve formátu HH:MM.")
    match = WAKE_PATTERN.fullmatch(wake_text.strip())
    if not match:
        raise ValueError("Zadej čas probuzení ve formátu HH:MM, například 07:00.")
    hour, minute = int(match.group(1)), int(match.group(2))
    local_now = datetime.fromtimestamp(now)
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    wake = candidate.timestamp()
    if wake <= now + 59:
        wake = (candidate + timedelta(days=1)).timestamp()
    if wake - now < MIN_HORIZON_SECONDS:
        wake = (candidate + timedelta(days=1)).timestamp()
    if wake - now > MAX_HORIZON_SECONDS + 60:
        raise ValueError("Noční plán podporuje horizont nejvýše 24 hodin.")
    return wake


def _resource_amounts(value: Any) -> tuple[dict[str, float], bool]:
    result = {key: 0.0 for key in RESOURCE_KEYS}
    found = False
    if isinstance(value, (list, tuple)):
        for index, key in enumerate(RESOURCE_KEYS):
            if index < len(value):
                item = number(value[index])
                if item is not None:
                    result[key] = item
                    found = True
        return result, found
    if not isinstance(value, dict):
        return result, False
    normalized = {str(key).strip().lower(): item for key, item in value.items()}
    for index, key in enumerate(RESOURCE_KEYS, 1):
        aliases = RESOURCE_ALIASES[key] | {str(index), f"resource{index}", f"r{index}"}
        for alias in aliases:
            if alias in normalized:
                item = number(normalized[alias])
                if item is not None:
                    result[key] = item
                    found = True
                break
    return result, found


def _resources_from_movement(data: dict[str, Any]) -> dict[str, float]:
    for container in ("resources", "transportedResources", "shipmentResources", "res"):
        if container in data:
            amounts, found = _resource_amounts(data[container])
            if found:
                return amounts
    amounts, found = _resource_amounts(data)
    return amounts if found else {key: 0.0 for key in RESOURCE_KEYS}


def _destination_id(data: dict[str, Any]) -> str | None:
    value = _pick(
        data,
        "targetVillageId", "toVillageId", "destinationVillageId", "villageIdTarget",
        "targetId", "toId", "destinationId",
    )
    if isinstance(value, (str, int)):
        return str(value)
    for key in ("target", "to", "destination"):
        nested = data.get(key)
        if isinstance(nested, dict):
            value = _pick(nested, "villageId", "id")
            if value is not None:
                return str(value)
        elif isinstance(nested, (str, int)):
            return str(nested)
    return None


def _incoming_trade_events(
    cache: dict[str, dict[str, Any]], now: float, wake: float, own_ids: set[str],
) -> list[dict[str, Any]]:
    """Known resource shipments that will arrive in own villages during the night."""
    found: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    for name in sorted(cache):
        entity = cache[name]
        entity_type = name.partition(":")[0]
        if entity_type not in {"Movement", "Troops", "TroopsMovementInfo"}:
            continue
        original = _as_dict(entity.get("data"))
        data = original
        if entity_type == "Troops":
            movement = _as_dict(original.get("movement"))
            if not movement:
                continue
            data = {**original, **movement}
        destination = _destination_id(data)
        if destination not in own_ids:
            continue
        arrival = _finite_time(_pick(data, "arrivalTime", "timeEnd", "finishTime", "timeFinish", "endTime", "arrival"))
        if arrival is None or arrival <= now or arrival > wake + 1:
            continue
        resources = _resources_from_movement(data)
        if not any(amount > EPSILON for amount in resources.values()):
            continue
        troops = _pick(data, "troops", "units", "army") or original.get("troops", original.get("units"))
        movement_id = _pick(data, "troopId", "id")
        if movement_id in (None, ""):
            movement_id = name.partition(":")[2] if name.startswith("Troops:") else name
        score = (2 if troops else 0) + 1
        key = (destination, str(movement_id))
        previous = found.get(key)
        if previous and previous[0] > score:
            continue
        found[key] = (score, {
            "movement_id": str(movement_id),
            "village_id": destination,
            "arrival_time": arrival,
            "resources": {key: max(0.0, value) for key, value in resources.items() if value > EPSILON},
        })
    events = [item[1] for item in found.values()]
    events.sort(key=lambda item: (item["arrival_time"], item["village_id"], item["movement_id"]))
    return events


def _grouped_buildings(cache: dict[str, dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    grouped: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for name, entity in cache.items():
        if not name.startswith("Building:"):
            continue
        data = data_of(entity)
        village_id = str(data.get("villageId", ""))
        if village_id:
            grouped[village_id][name] = data
    return grouped


def _upgrade_effects(record: dict[str, Any], old_level: int, new_level: int) -> dict[str, Any] | None:
    building_type = integer(record.get("buildingType"))
    if building_type is None:
        return None
    event: dict[str, Any] = {}
    resource = RESOURCE_TYPES.get(building_type)
    if resource:
        old_effect = building_effect(record, old_level)
        new_effect = building_effect(record, new_level)
        if old_effect is None or new_effect is None:
            return None
        event["resource"] = resource
        event["base_delta"] = new_effect - old_effect
    bonus_resource = BONUS_BUILDINGS.get(building_type)
    if bonus_resource:
        old_effect = building_effect(record, old_level)
        new_effect = building_effect(record, new_level)
        if old_effect is None or new_effect is None or 100 + old_effect <= 0:
            return None
        event["resource"] = bonus_resource
        event["percent_delta"] = (new_effect - old_effect) / 100.0
    old_supply = supply_at(record, old_level)
    new_supply = supply_at(record, new_level)
    if old_supply is None or new_supply is None:
        return None
    event["supply_delta"] = new_supply - old_supply
    if building_type in {10, 11}:
        capacity = building_effect(record, new_level)
        if capacity is None:
            return None
        event["capacity"] = capacity
        event["capacity_resource"] = "crop" if building_type == 11 else "other"
    return event


def _waiting_loop_item(
    cache: dict[str, dict[str, Any]], village_id: str, sim: VillageSimulation,
    building_map: dict[int, dict[str, Any]], now: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read the village's armed waiting-loop entry (queue type 4), if any."""
    entity = cache.get(f"BuildingQueue:{village_id}")
    if not entity:
        return None, None
    data = _as_dict(entity.get("data"))
    queues = data.get("queues")
    records: list[dict[str, Any]] = []
    if isinstance(queues, dict):
        raw = queues.get("4", queues.get(4, []))
        if isinstance(raw, list):
            records = [item for item in raw if isinstance(item, dict)]
    if not records:
        return None, None
    candidates: list[tuple[int, dict[str, Any], str | None]] = []
    for record in records:
        slot = integer(_pick(record, "locationId", "slot", "location", "position"))
        building_type = integer(_pick(record, "buildingType", "building_type", "gid"))
        if slot is None or slot not in building_map:
            continue
        building = building_map[slot]
        if building_type is not None and integer(building.get("buildingType")) not in (None, building_type):
            continue
        current = integer(building.get("lvl"))
        lvl_next = integer(building.get("lvlNext"))
        if current is None or lvl_next is None or building.get("isMaxLvl") is True:
            continue
        active_for_slot = [event for event in sim.events if event.get("slot") == slot]
        base_level = current + sum(1 for event in active_for_slot if number(event.get("time")) is not None and number(event.get("time")) > now)
        target = base_level + 1
        if target > lvl_next:
            continue
        costs_raw = building.get("nextUpgradeCosts")
        times_raw = building.get("nextUpgradeTimes")
        costs = resource_map(_as_dict(costs_raw).get(str(target))) if isinstance(costs_raw, dict) else None
        build_seconds = number(_as_dict(times_raw).get(str(target))) if isinstance(times_raw, dict) else None
        if costs is None or build_seconds is None or build_seconds <= 0:
            candidates.append((slot, {}, f"Chybí cena nebo doba úrovně {target} pro Vyčkávací smyčku ({BUILDING_NAMES.get(integer(building.get('buildingType')) or 0, 'budova')})."))
            continue
        effects = _upgrade_effects(building, target - 1, target)
        if effects is None:
            candidates.append((slot, {}, f"Chybí efekt úrovně {target} pro Vyčkávací smyčku ({BUILDING_NAMES.get(integer(building.get('buildingType')) or 0, 'budova')})."))
            continue
        item = {
            "slot": slot,
            "building_type": integer(building.get("buildingType")),
            "name": BUILDING_NAMES.get(integer(building.get("buildingType")) or 0, f"Budova {building.get('buildingType')}"),
            "target_level": target,
            "costs": {key: float(costs[key]) for key in RESOURCE_KEYS},
            "build_seconds": float(build_seconds),
            "effects": effects,
            "source": "queue",
        }
        candidates.append((slot, item, None))
    valid = [item for _, item, _ in candidates if item]
    if not valid:
        reason = next((reason for _, _, reason in candidates if reason), None)
        return None, reason
    valid.sort(key=lambda item: item["slot"])
    if len(valid) > 1:
        chosen = valid[0]
        return chosen, "Ve Vyčkávací smyčce je více položek; plán modeluje první z nich."
    return valid[0], None


def _segment_amount(segment: dict[str, Any], resource: str, moment: float) -> float:
    storage = segment["storage"][resource]
    rate = segment["rates"][resource]
    capacity = segment["capacities"][resource]
    elapsed = max(0.0, moment - segment["start"])
    amount = storage + rate * elapsed / 3600.0
    amount = max(0.0, amount)
    if capacity > 0:
        amount = min(capacity, amount)
    return amount


def _run_segments(
    sim: VillageSimulation,
    now: float,
    horizon: float,
    trades: list[dict[str, Any]],
    outgoing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    waiting: dict[str, Any] | None,
    wait_start: float | None,
) -> dict[str, Any]:
    state_now = sim.state(now, now)
    storage = {key: max(0.0, number(state_now["storage"].get(key)) or 0.0) for key in RESOURCE_KEYS}
    capacities = {key: max(0.0, number(state_now["capacities"].get(key)) or 0.0) for key in RESOURCE_KEYS}
    base = {key: number(state_now["base"].get(key)) or 0.0 for key in RESOURCE_KEYS}
    percent = {key: number(state_now["percent_bonus"].get(key)) or 0.0 for key in RESOURCE_KEYS}
    flat = {key: number(sim.flat_production.get(key)) or 0.0 for key in RESOURCE_KEYS}
    supply_buildings = number(state_now.get("supply_buildings")) or 0.0
    supply_troops = number(sim.supply_troops) or 0.0

    def current_rates() -> dict[str, float]:
        result = {key: base[key] * (1.0 + percent[key]) + flat[key] for key in RESOURCE_KEYS}
        result["crop"] -= supply_buildings + supply_troops
        return result

    now_storage = dict(storage)
    now_capacities = dict(capacities)
    now_rates = current_rates()

    departed = {key: 0.0 for key in RESOURCE_KEYS}
    warnings: list[str] = []
    for movement in outgoing or []:
        for key, amount in _as_dict(movement.get("resources")).items():
            if key not in RESOURCE_KEYS:
                continue
            value = max(0.0, number(amount) or 0.0)
            if value <= EPSILON:
                continue
            if storage[key] + EPSILON < value:
                warnings.append(f"Plánovaná zásilka {RESOURCE_NAMES[key]} překračuje dostupné zásoby o {_r0(value - storage[key])}.")
            storage[key] = max(0.0, storage[key] - value)
            departed[key] += value

    loss = {key: 0.0 for key in RESOURCE_KEYS}
    deficit = {key: 0.0 for key in RESOURCE_KEYS}
    depletion_time: dict[str, float | None] = {key: None for key in RESOURCE_KEYS}
    episodes: dict[str, list[dict[str, Any]]] = {key: [] for key in RESOURCE_KEYS}
    active_episode: dict[str, dict[str, Any] | None] = {key: None for key in RESOURCE_KEYS}
    applied: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []

    def add_loss(resource: str, start: float, end: float, amount: float) -> None:
        if amount <= 0.0:
            return
        loss[resource] += amount
        episode = active_episode[resource]
        if episode is None or episode.get("closed"):
            episode = {"start": start, "end": end, "lost": 0.0, "closed": False}
            active_episode[resource] = episode
            episodes[resource].append(episode)
        episode["end"] = max(episode["end"], end)
        episode["lost"] += amount

    def close_episode(resource: str, moment: float) -> None:
        episode = active_episode[resource]
        if episode is not None and not episode.get("closed"):
            episode["end"] = max(episode["start"], episode["end"])
            episode["closed"] = True

    def advance(start: float, end: float, rates: dict[str, float]) -> None:
        dt = end - start
        if dt <= 0.0:
            return
        for key in RESOURCE_KEYS:
            rate = rates[key]
            amount = storage[key]
            capacity = capacities[key]
            if rate > EPSILON:
                if capacity > 0.0:
                    if amount >= capacity - 1e-6:
                        add_loss(key, start, end, rate * dt / 3600.0)
                        storage[key] = capacity
                    else:
                        fill_seconds = (capacity - amount) / rate * 3600.0
                        if fill_seconds < dt - 1e-9:
                            add_loss(key, start + fill_seconds, end, rate * (dt - fill_seconds) / 3600.0)
                            storage[key] = capacity
                        else:
                            storage[key] = min(capacity, amount + rate * dt / 3600.0)
                else:
                    storage[key] = amount + rate * dt / 3600.0
            elif rate < -EPSILON:
                close_episode(key, start)
                if amount <= EPSILON:
                    storage[key] = 0.0
                    if depletion_time[key] is None:
                        depletion_time[key] = start
                    deficit[key] += (-rate) * dt / 3600.0
                else:
                    zero_seconds = amount / (-rate) * 3600.0
                    if zero_seconds <= dt + 1e-9:
                        storage[key] = 0.0
                        if depletion_time[key] is None:
                            depletion_time[key] = start + zero_seconds
                        deficit[key] += (-rate) * max(0.0, dt - zero_seconds) / 3600.0
                    else:
                        storage[key] = amount + rate * dt / 3600.0
            else:
                close_episode(key, start)
                storage[key] = max(0.0, amount)
                if capacity > 0.0:
                    storage[key] = min(capacity, storage[key])

    def apply_effect(effect: dict[str, Any]) -> None:
        nonlocal supply_buildings
        resource = effect.get("resource")
        if resource and "base_delta" in effect:
            base[resource] += float(effect["base_delta"])
        if resource and "percent_delta" in effect:
            percent[resource] += float(effect["percent_delta"])
        supply_buildings += float(effect.get("supply_delta", 0.0) or 0.0)
        if "capacity" in effect:
            value = float(effect["capacity"])
            if effect.get("capacity_resource") == "crop":
                capacities["crop"] = value
            else:
                for key in ("wood", "clay", "iron"):
                    capacities[key] = value

    def add_resources(resources: dict[str, float], moment: float) -> None:
        for key, raw_amount in resources.items():
            if key not in RESOURCE_KEYS:
                continue
            amount = max(0.0, number(raw_amount) or 0.0)
            if amount <= EPSILON:
                continue
            capacity = capacities[key]
            total = storage[key] + amount
            if capacity > 0.0 and total > capacity + 1e-6:
                excess = total - capacity
                storage[key] = capacity
                add_loss(key, moment, moment, excess)
            else:
                storage[key] = total

    def pay_costs(costs: dict[str, float], moment: float) -> None:
        for key in RESOURCE_KEYS:
            cost = max(0.0, float(costs.get(key, 0.0) or 0.0))
            if cost <= EPSILON:
                continue
            if storage[key] + EPSILON < cost:
                warnings.append(f"Vyčkávací smyčka nemá na {RESOURCE_NAMES[key]} ({_r0(cost)}); chybí {_r0(cost - storage[key])}.")
            storage[key] = max(0.0, storage[key] - cost)

    actions: list[dict[str, Any]] = []
    for event in sim.events:
        event_time = number(event.get("time"))
        if event_time is None or event_time <= now + 1e-6 or event_time > horizon + 1e-6:
            continue
        actions.append({"time": event_time, "priority": 10, "kind": "building_complete", "event": event})
    for movement in trades:
        arrival = number(movement.get("arrival_time"))
        if arrival is None or arrival <= now + 1e-6 or arrival > horizon + 1e-6:
            continue
        actions.append({"time": arrival, "priority": 30, "kind": "trade_in", "movement": movement})
    for movement in incoming:
        arrival = number(movement.get("time"))
        if arrival is None or arrival <= now + 1e-6 or arrival > horizon + 1e-6:
            continue
        actions.append({"time": arrival, "priority": 35, "kind": "planned_in", "movement": movement})
    if waiting is not None and wait_start is not None and wait_start <= horizon + 1e-6:
        actions.append({"time": wait_start, "priority": 50, "kind": "waiting_start", "waiting": waiting})
        finish = wait_start + float(waiting["build_seconds"])
        if finish <= horizon + 1e-6:
            actions.append({"time": finish, "priority": 20, "kind": "waiting_complete", "waiting": waiting})

    events_by_time: dict[float, list[dict[str, Any]]] = defaultdict(list)
    for action in actions:
        action["time"] = round(max(now, min(horizon, float(action["time"]))), 3)
        events_by_time[action["time"]].append(action)

    def apply_at(moment: float) -> None:
        for action in sorted(events_by_time.get(round(moment, 3), []), key=lambda item: item["priority"]):
            kind = action["kind"]
            if kind == "building_complete":
                event = action["event"]
                apply_effect(event)
                applied.append({
                    "time": moment, "kind": kind, "slot": event.get("slot"),
                    "building_type": event.get("building_type"),
                })
            elif kind == "waiting_complete":
                wait_item = action["waiting"]
                apply_effect(wait_item["effects"])
                applied.append({
                    "time": moment, "kind": kind, "slot": wait_item.get("slot"),
                    "building_type": wait_item.get("building_type"),
                    "target_level": wait_item.get("target_level"),
                })
            elif kind in {"trade_in", "planned_in"}:
                movement = action["movement"]
                resources = {key: value for key, value in _as_dict(movement.get("resources")).items() if key in RESOURCE_KEYS}
                add_resources(resources, moment)
                applied.append({
                    "time": moment, "kind": kind, "resources": resources,
                    "movement_id": movement.get("movement_id"),
                    "shipment_id": movement.get("shipment_id"),
                })
            elif kind == "waiting_start":
                wait_item = action["waiting"]
                pay_costs(wait_item["costs"], moment)
                applied.append({
                    "time": moment, "kind": kind, "slot": wait_item.get("slot"),
                    "building_type": wait_item.get("building_type"),
                    "target_level": wait_item.get("target_level"),
                    "costs": dict(wait_item["costs"]),
                })

    boundaries = sorted(set([now, horizon] + [moment for moment in events_by_time if now <= moment <= horizon]))
    apply_at(now)
    rates = current_rates()
    cursor = now
    for boundary in boundaries[1:]:
        segments.append({
            "start": cursor,
            "end": boundary,
            "storage": dict(storage),
            "capacities": dict(capacities),
            "rates": dict(rates),
        })
        advance(cursor, boundary, rates)
        cursor = boundary
        apply_at(cursor)
        rates = current_rates()
        for key in RESOURCE_KEYS:
            episode = active_episode[key]
            if episode is not None and not episode.get("closed"):
                if rates[key] <= EPSILON or capacities[key] <= 0.0 or storage[key] < capacities[key] - 1e-6:
                    close_episode(key, cursor)
    for key in RESOURCE_KEYS:
        close_episode(key, horizon)

    return {
        "segments": segments,
        "now_state": {
            "storage": now_storage,
            "capacities": now_capacities,
            "rates": now_rates,
        },
        "departed": departed,
        "wake": {
            "time": horizon,
            "storage": dict(storage),
            "capacities": dict(capacities),
            "rates": dict(rates),
        },
        "loss": loss,
        "deficit": deficit,
        "depletion_time": depletion_time,
        "episodes": episodes,
        "applied": applied,
        "warnings": warnings,
    }


def _earliest_affordable_time(
    result: dict[str, Any], costs: dict[str, float], queue_free: float, now: float, horizon: float,
) -> float | None:
    start = max(now, queue_free)
    if start > horizon + 1e-6:
        return None
    normalised = {key: max(0.0, float(costs.get(key, 0.0) or 0.0)) for key in RESOURCE_KEYS}
    for segment in result["segments"]:
        if segment["end"] <= start + 1e-9:
            continue
        if segment["start"] > horizon + 1e-9:
            break
        a = max(start, segment["start"])
        b = min(horizon, segment["end"])
        if b < a - 1e-9:
            continue
        capacities = segment["capacities"]
        rates = segment["rates"]
        storage_at_a = {key: _segment_amount(segment, key, a) for key in RESOURCE_KEYS}
        feasible = True
        required = a
        for key in RESOURCE_KEYS:
            cost = normalised[key]
            if cost <= EPSILON:
                continue
            capacity = capacities[key]
            if capacity > 0.0 and cost > capacity + EPSILON:
                feasible = False
                break
            current = storage_at_a[key]
            if current >= cost - EPSILON:
                continue
            rate = rates[key]
            if rate <= EPSILON:
                feasible = False
                break
            needed = a + (cost - current) / rate * 3600.0
            if capacity > 0.0:
                fill_time = a + (capacity - current) / rate * 3600.0
                if cost > capacity + EPSILON or needed > fill_time + EPSILON:
                    feasible = False
                    break
            if needed > b + EPSILON:
                feasible = False
                break
            required = max(required, needed)
        if feasible:
            for key in RESOURCE_KEYS:
                cost = normalised[key]
                if cost <= EPSILON:
                    continue
                elapsed = required - a
                amount = storage_at_a[key] + rates[key] * elapsed / 3600.0
                capacity = capacities[key]
                if capacity > 0.0:
                    amount = min(capacity, amount)
                amount = max(0.0, amount)
                if amount < cost - EPSILON:
                    feasible = False
                    break
        if feasible:
            return min(horizon, max(a, required))
    wake = result["wake"]
    if all(
        (wake["capacities"][key] <= 0.0 or normalised[key] <= wake["capacities"][key] + EPSILON)
        and wake["storage"][key] >= normalised[key] - EPSILON
        for key in RESOURCE_KEYS
    ):
        return horizon
    return None


def _simulate_village(
    sim: VillageSimulation,
    now: float,
    wake: float,
    trades: list[dict[str, Any]],
    outgoing: list[dict[str, Any]] | None,
    incoming: list[dict[str, Any]] | None,
    waiting: dict[str, Any] | None,
) -> dict[str, Any]:
    outgoing = outgoing or []
    incoming = incoming or []
    baseline = _run_segments(sim, now, wake, trades, outgoing, incoming, None, None)
    wait_start: float | None = None
    if waiting is not None:
        future_active = [
            number(event.get("time")) for event in sim.events
            if number(event.get("time")) is not None and number(event.get("time")) > now + 1e-6
        ]
        queue_free = max([now] + [moment for moment in future_active if moment is not None])
        wait_start = _earliest_affordable_time(baseline, waiting["costs"], queue_free, now, wake)
    result = _run_segments(sim, now, wake, trades, outgoing, incoming, waiting, wait_start)
    result["waiting_start"] = wait_start
    result["waiting_finish"] = (
        wait_start + float(waiting["build_seconds"]) if waiting is not None and wait_start is not None else None
    )
    return result


def _state_at(result: dict[str, Any], moment: float) -> dict[str, dict[str, float]]:
    wake = result["wake"]
    if moment >= wake["time"] - 1e-9:
        return {"storage": dict(wake["storage"]), "capacities": dict(wake["capacities"]), "rates": dict(wake["rates"])}
    segments = result["segments"]
    if not segments:
        return {"storage": dict(wake["storage"]), "capacities": dict(wake["capacities"]), "rates": dict(wake["rates"])}
    starts = [segment["start"] for segment in segments]
    index = bisect.bisect_right(starts, moment + 1e-9) - 1
    index = max(0, min(index, len(segments) - 1))
    segment = segments[index]
    return {
        "storage": {key: _segment_amount(segment, key, moment) for key in RESOURCE_KEYS},
        "capacities": dict(segment["capacities"]),
        "rates": dict(segment["rates"]),
    }


def _min_slack_after(result: dict[str, Any], moment: float, resource: str) -> float:
    wake = result["wake"]
    horizon = wake["time"]
    if moment >= horizon - 1e-9:
        capacity = wake["capacities"][resource]
        if capacity <= 0.0:
            return 0.0
        room = max(0.0, capacity - wake["storage"][resource])
        growth = max(0.0, wake["rates"][resource]) * (moment - horizon) / 3600.0
        return max(0.0, room - growth)
    best = math.inf
    for segment in result["segments"]:
        if segment["end"] <= moment + 1e-9:
            continue
        a = max(moment, segment["start"])
        b = segment["end"]
        if b < a - 1e-9:
            continue
        capacity = segment["capacities"][resource]
        if capacity <= 0.0:
            return 0.0
        for point in (a, b):
            best = min(best, capacity - _segment_amount(segment, resource, point))
    capacity = wake["capacities"][resource]
    if capacity <= 0.0:
        return 0.0
    best = min(best, capacity - wake["storage"][resource])
    if best is math.inf:
        return 0.0
    return max(0.0, best)


def _first_episode_time(result: dict[str, Any], resource: str) -> float | None:
    episodes = [item for item in result["episodes"][resource] if item["lost"] > EPSILON]
    return min(item["start"] for item in episodes) if episodes else None


def _last_episode_end(result: dict[str, Any], resource: str) -> float | None:
    episodes = [item for item in result["episodes"][resource] if item["lost"] > EPSILON]
    return max(item["end"] for item in episodes) if episodes else None


def _fmt_amount(value: float) -> str:
    return f"{_r0(value):,}".replace(",", "\u00a0")


def _merchant_info(cache: dict[str, dict[str, Any]], village_id: str) -> dict[str, Any] | None:
    raw = merchant_data(cache, village_id)
    if raw is None:
        return None
    free = max(0, int(math.floor(raw["free"] + EPSILON)))
    total = max(0, int(round(raw["max"])))
    busy = max(0, total - free)
    return {
        "free": free,
        "busy": busy,
        "total": total,
        "carry": float(raw["carry"]),
        "speed": float(raw["speed"]),
    }


def _active_events(sim: VillageSimulation, building_map: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(
        sim.events,
        key=lambda event: (number(event.get("time")) or 0.0, integer(event.get("slot")) or 0),
    )
    per_slot: dict[int, int] = defaultdict(int)
    result: list[dict[str, Any]] = []
    for event in ordered:
        slot = integer(event.get("slot"))
        record = building_map.get(slot or 0, {})
        current = integer(record.get("lvl")) or 0
        per_slot[slot or 0] += 1
        building_type = integer(event.get("building_type")) or 0
        result.append({
            "time": number(event.get("time")) or 0.0,
            "slot": slot,
            "building_type": building_type,
            "name": BUILDING_NAMES.get(building_type, f"Budova {building_type}"),
            "target_level": current + per_slot[slot or 0],
            "event": event,
        })
    return result


def _free_finish_items(
    cache: dict[str, dict[str, Any]],
    village_names: dict[str, str],
    own_ids: set[str],
    now: float,
    reference_time: float,
) -> list[dict[str, Any]]:
    rules = data_of(cache.get("Rules:client", {}))
    can_finish = _as_dict(rules.get("can_finish_instantly"))
    time_free = number(rules.get("time_free")) or 300.0
    items: list[dict[str, Any]] = []
    for village_id in sorted(own_ids):
        entity = cache.get(f"BuildingQueue:{village_id}")
        if not entity:
            continue
        updated_at = number(entity.get("updated_at"))
        if updated_at is None or now - updated_at > 900:
            continue
        village_entity = cache.get(f"Village:{village_id}")
        village_type = integer(data_of(village_entity or {}).get("type"))
        if village_type is None or village_type in {4, 7}:
            continue
        queues = _as_dict(data_of(entity).get("queues"))
        if not isinstance(queues, dict):
            continue
        for queue_name in ("1", "2"):
            records = queues.get(queue_name, queues.get(int(queue_name), []))
            if not isinstance(records, list):
                continue
            for position, record in enumerate(records):
                if position != 0 or not isinstance(record, dict):
                    continue
                waiting_flag = record.get("waiting") is True or str(record.get("waiting", "")).lower() in {"1", "true", "yes"}
                if waiting_flag:
                    continue
                building_type = integer(_pick(record, "buildingType", "building_type", "gid"))
                if building_type is None or can_finish.get(str(building_type)) is not True:
                    continue
                start = _finite_time(_pick(record, "timeStart", "startTime", "started", "beginTime"))
                finish = _finite_time(_pick(record, "finished", "finishTime", "timeEnd", "endTime", "completionTime"))
                if start is None or finish is None:
                    continue
                if start > reference_time + 1e-6 or finish <= reference_time + 1e-6:
                    continue
                if finish > reference_time + time_free + 1e-6:
                    continue
                slot = integer(_pick(record, "locationId", "slot", "location", "position")) or 0
                items.append({
                    "village_id": village_id,
                    "village_name": village_names.get(village_id, f"Vesnice {village_id}"),
                    "slot": slot,
                    "building_type": building_type,
                    "building_name": BUILDING_NAMES.get(building_type, f"Budova {building_type}"),
                    "finish_time": finish,
                    "time_free": time_free,
                    "seconds_left": max(0.0, finish - reference_time),
                })
    items.sort(key=lambda item: (item["finish_time"], item["village_name"].casefold()))
    return items


def _suggestion_waiting_item(
    village_id: str,
    recommendation: dict[str, Any] | None,
    building_map: dict[int, dict[str, Any]],
) -> dict[str, Any] | None:
    if not recommendation:
        return None
    slot = integer(recommendation.get("slot"))
    building_type = integer(recommendation.get("building_type"))
    target = integer(recommendation.get("target_level"))
    if slot is None or building_type is None or target is None:
        return None
    record = building_map.get(slot)
    if not record or integer(record.get("buildingType")) != building_type:
        return None
    current = integer(record.get("lvl"))
    lvl_next = integer(record.get("lvlNext"))
    if current is None or lvl_next is None or target <= current or target > lvl_next:
        return None
    if integer(recommendation.get("queued_level")) != target - 1:
        return None
    costs_raw = recommendation.get("costs")
    build_seconds = number(recommendation.get("build_seconds"))
    if not isinstance(costs_raw, dict) or build_seconds is None or build_seconds <= 0:
        return None
    costs = {key: max(0.0, number(costs_raw.get(key)) or 0.0) for key in RESOURCE_KEYS}
    effects = _upgrade_effects(record, target - 1, target)
    if effects is None:
        return None
    return {
        "slot": slot,
        "building_type": building_type,
        "name": BUILDING_NAMES.get(building_type, f"Budova {building_type}"),
        "target_level": target,
        "costs": costs,
        "build_seconds": float(build_seconds),
        "effects": effects,
        "source": "waiting_loop_suggestion",
    }


def _estimate_start_after_wake(
    wake_state: dict[str, Any], waiting: dict[str, Any], queue_free_at_wake: float, wake: float,
) -> float | None:
    start = max(wake, queue_free_at_wake)
    required = start
    for key in RESOURCE_KEYS:
        cost = max(0.0, float(waiting["costs"].get(key, 0.0) or 0.0))
        if cost <= EPSILON:
            continue
        capacity = wake_state["capacities"][key]
        if capacity > 0.0 and cost > capacity + EPSILON:
            return None
        deficit = cost - wake_state["storage"][key]
        if deficit <= EPSILON:
            continue
        rate = wake_state["rates"][key]
        if rate <= EPSILON:
            return None
        required = max(required, start + deficit / rate * 3600.0)
    horizon = start + 366 * 24 * 3600
    return required if required <= horizon else None


def _allocate_shipments(vdata: dict[str, dict[str, Any]], now: float, wake: float) -> dict[str, Any]:
    """Greedy, conservative plan of shipments sent before going to sleep."""
    horizon_hours = (wake - now) / 3600.0
    available: dict[str, dict[str, float]] = {}
    merchants_left: dict[str, int] = {}
    for village_id, village in vdata.items():
        baseline = village["baseline"]
        now_storage = baseline["now_state"]["storage"]
        now_rates = baseline["now_state"]["rates"]
        reserve = {key: 0.0 for key in RESOURCE_KEYS}
        for key in RESOURCE_KEYS:
            if now_rates[key] < -EPSILON:
                reserve[key] += (-now_rates[key]) * horizon_hours
        waiting = village.get("plan_waiting")
        if waiting is not None:
            for key in RESOURCE_KEYS:
                reserve[key] += max(0.0, float(waiting["costs"].get(key, 0.0) or 0.0))
        available[village_id] = {
            key: max(0.0, now_storage[key] - reserve[key]) for key in RESOURCE_KEYS
        }
        merchants = village.get("merchants")
        merchants_left[village_id] = int(merchants["free"]) if merchants else 0
    dest_alloc: dict[tuple[str, str], float] = defaultdict(float)
    shipments: list[dict[str, Any]] = []
    unresolved_crop: list[dict[str, Any]] = []
    unresolved_overflow: list[dict[str, Any]] = []

    def travel_to(source_id: str, destination_id: str) -> float | None:
        source = vdata[source_id]
        merchant = source.get("merchants")
        if not merchant or merchant["carry"] <= 0 or merchant["speed"] <= 0:
            return None
        value = travel_seconds(source["sim"], vdata[destination_id]["sim"], merchant)
        if value is None or not math.isfinite(value) or value < 0:
            return None
        return value

    # 1) Crop rescue: prevent crop from reaching zero before wake-up.
    rescue_needs: list[dict[str, Any]] = []
    for village_id, village in vdata.items():
        baseline = village["baseline"]
        wake_state = baseline["wake"]
        raw_final = wake_state["storage"]["crop"] - baseline["deficit"]["crop"]
        wake_rate = wake_state["rates"]["crop"]
        safety = max(0.0, -wake_rate) * 2.0  # keep roughly two hours of consumption after waking
        depletion = baseline["depletion_time"]["crop"]
        if depletion is not None or raw_final < safety - EPSILON:
            need = max(0.0, safety - raw_final)
            if need > 1.0:
                deadline = min(wake, depletion - 60.0) if depletion is not None else wake
                rescue_needs.append({
                    "village_id": village_id,
                    "name": village["name"],
                    "need": need,
                    "deadline": max(now + 1.0, deadline),
                    "depletion_time": depletion,
                })
    rescue_needs.sort(key=lambda item: (item["depletion_time"] if item["depletion_time"] is not None else wake, -item["need"]))
    for need in rescue_needs:
        destination_id = need["village_id"]
        remaining = need["need"]
        candidates: list[tuple[float, str]] = []
        for source_id in vdata:
            if source_id == destination_id or merchants_left.get(source_id, 0) <= 0:
                continue
            if available[source_id]["crop"] < 1.0:
                continue
            travel = travel_to(source_id, destination_id)
            if travel is None or now + travel > need["deadline"] + 1e-6:
                continue
            candidates.append((travel, source_id))
        candidates.sort(key=lambda item: (item[0], vdata[item[1]]["name"].casefold()))
        for travel, source_id in candidates:
            if remaining < 1.0 or merchants_left[source_id] <= 0:
                continue
            merchant = vdata[source_id]["merchants"]
            carry = float(merchant["carry"])
            capacity = merchants_left[source_id] * carry
            amount = min(remaining, available[source_id]["crop"], capacity)
            amount_int = int(math.floor(amount + 1e-9))
            if amount_int < 1:
                continue
            merchants_used = int(math.ceil(amount_int / carry - 1e-9))
            if merchants_used > merchants_left[source_id]:
                continue
            arrival = now + travel
            depletion = need["depletion_time"]
            reason = (
                f"Doplnit obilí do {need['name']}, aby nedošlo k vyčerpání"
                + (f" (odhad vyčerpání {_clock(depletion)})" if depletion is not None else " do probuzení")
                + "."
            )
            shipments.append({
                "type": "crop_rescue",
                "priority": "critical",
                "source_id": source_id,
                "source_name": vdata[source_id]["name"],
                "destination_id": destination_id,
                "destination_name": need["name"],
                "resources": {"crop": amount_int},
                "merchants": merchants_used,
                "carry": _r0(carry),
                "travel_seconds": _r1(travel),
                "send_time": now,
                "arrival_time": arrival,
                "return_time": now + 2.0 * travel,
                "saves": {"crop": 0},
                "rescued": {"crop": amount_int},
                "reason": reason,
            })
            remaining -= amount_int
            available[source_id]["crop"] -= amount_int
            merchants_left[source_id] -= merchants_used
            dest_alloc[(destination_id, "crop")] += amount_int
        if remaining > 1.0:
            unresolved_crop.append({
                "village_id": destination_id,
                "village_name": need["name"],
                "missing": remaining,
                "depletion_time": need["depletion_time"],
            })

    # 2) Overflow avoidance: move surplus to villages with safe space at arrival.
    needs_by_source: dict[str, list[dict[str, Any]]] = {}
    for village_id, village in vdata.items():
        baseline = village["baseline"]
        needs: list[dict[str, Any]] = []
        for key in RESOURCE_KEYS:
            loss = baseline["loss"][key]
            if loss <= 1.0:
                continue
            amount = min(loss, available[village_id][key])
            if amount < 1.0:
                continue
            needs.append({
                "resource": key,
                "amount": amount,
                "loss": loss,
                "first_time": _first_episode_time(baseline, key),
                "end_time": _last_episode_end(baseline, key),
            })
        if needs:
            needs.sort(key=lambda item: (
                item["first_time"] if item["first_time"] is not None else wake,
                -item["amount"],
                RESOURCE_KEYS.index(item["resource"]),
            ))
            needs_by_source[village_id] = needs
    source_order = sorted(
        needs_by_source,
        key=lambda village_id: (
            min(item["first_time"] if item["first_time"] is not None else wake for item in needs_by_source[village_id]),
            vdata[village_id]["name"].casefold(),
        ),
    )
    for source_id in source_order:
        needs = needs_by_source[source_id]
        merchant = vdata[source_id].get("merchants")
        if not merchant or merchant["carry"] <= 0 or merchants_left.get(source_id, 0) <= 0:
            continue
        carry = float(merchant["carry"])
        while merchants_left[source_id] > 0 and any(item["amount"] >= 1.0 for item in needs):
            capacity_left = merchants_left[source_id] * carry
            best: tuple[tuple[float, float, str], str, dict[str, float], float] | None = None
            for destination_id, destination in vdata.items():
                if destination_id == source_id:
                    continue
                travel = travel_to(source_id, destination_id)
                if travel is None:
                    continue
                arrival = now + travel
                rooms: dict[str, float] = {}
                achievable = 0.0
                for item in needs:
                    if item["amount"] < 1.0:
                        continue
                    key = item["resource"]
                    slack = _min_slack_after(destination["baseline"], arrival, key)
                    room = max(0.0, slack - dest_alloc[(destination_id, key)])
                    rooms[key] = room
                    achievable += min(item["amount"], room)
                if achievable < 1.0:
                    continue
                score = (min(achievable, capacity_left), -travel, destination["name"].casefold())
                if best is None or score > best[0]:
                    best = (score, destination_id, rooms, travel)
            if best is None:
                break
            _, destination_id, rooms, travel = best
            cargo: dict[str, int] = {}
            total = 0
            for item in needs:
                if item["amount"] < 1.0 or total >= capacity_left - 1e-9:
                    continue
                key = item["resource"]
                room = rooms.get(key, 0.0)
                amount = min(item["amount"], room, capacity_left - total)
                amount_int = int(math.floor(amount + 1e-9))
                if amount_int < 1:
                    continue
                cargo[key] = cargo.get(key, 0) + amount_int
                total += amount_int
            if total < 1:
                break
            merchants_used = int(math.ceil(total / carry - 1e-9))
            if merchants_used > merchants_left[source_id]:
                break
            arrival = now + travel
            reason_parts: list[str] = []
            overflow_times: dict[str, float | None] = {}
            earliest: float | None = None
            for key, amount in cargo.items():
                item = next(entry for entry in needs if entry["resource"] == key)
                overflow_times[key] = item["first_time"]
                if item["first_time"] is not None:
                    earliest = item["first_time"] if earliest is None else min(earliest, item["first_time"])
                    reason_parts.append(f"{RESOURCE_NAMES[key]} (přetéká od {_clock(item['first_time'])})")
                else:
                    reason_parts.append(RESOURCE_NAMES[key])
            priority = "critical" if earliest is not None and earliest <= now + 7200 else "high"
            shipments.append({
                "type": "overflow",
                "priority": priority,
                "source_id": source_id,
                "source_name": vdata[source_id]["name"],
                "destination_id": destination_id,
                "destination_name": vdata[destination_id]["name"],
                "resources": dict(cargo),
                "merchants": merchants_used,
                "carry": _r0(carry),
                "travel_seconds": _r1(travel),
                "send_time": now,
                "arrival_time": arrival,
                "return_time": now + 2.0 * travel,
                "saves": dict(cargo),
                "rescued": {},
                "overflow_times": overflow_times,
                "reason": "Zamezit přetečení: " + ", ".join(reason_parts) + ".",
            })
            for key, amount in cargo.items():
                for item in needs:
                    if item["resource"] == key:
                        item["amount"] -= amount
                        break
                available[source_id][key] -= amount
                dest_alloc[(destination_id, key)] += amount
            merchants_left[source_id] -= merchants_used

    for source_id, needs in needs_by_source.items():
        for item in needs:
            if item["amount"] >= 1.0:
                unresolved_overflow.append({
                    "village_id": source_id,
                    "village_name": vdata[source_id]["name"],
                    "resource": item["resource"],
                    "remaining": item["amount"],
                    "loss": item["loss"],
                    "first_time": item["first_time"],
                })

    shipments.sort(key=lambda item: (
        0 if item["type"] == "crop_rescue" else 1,
        item["arrival_time"] if item["type"] == "crop_rescue" else (
            min((value for value in item.get("overflow_times", {}).values() if value is not None), default=wake)
        ),
        item["source_name"].casefold(),
        item["destination_name"].casefold(),
    ))
    for index, shipment in enumerate(shipments, 1):
        shipment["id"] = f"t-{index}"
    return {
        "shipments": shipments,
        "unresolved_crop": unresolved_crop,
        "unresolved_overflow": unresolved_overflow,
    }


def _rates_around(result: dict[str, Any], moment: float) -> tuple[dict[str, float], dict[str, float]]:
    before = dict(result["now_state"]["rates"])
    after = dict(result["segments"][0]["rates"]) if result["segments"] else dict(result["wake"]["rates"])
    for segment in result["segments"]:
        if abs(segment["end"] - moment) <= 0.005:
            before = dict(segment["rates"])
        if abs(segment["start"] - moment) <= 0.005:
            after = dict(segment["rates"])
    return before, after


def _event_effect_text(event: dict[str, Any], before: dict[str, float], after: dict[str, float]) -> str:
    parts: list[str] = []
    if "capacity" in event:
        label = "kapacita sýpky" if event.get("capacity_resource") == "crop" else "kapacita skladu"
        parts.append(f"{label} → {_fmt_amount(event['capacity'])}")
    resource = event.get("resource")
    if resource in RESOURCE_KEYS:
        delta = after.get(resource, 0.0) - before.get(resource, 0.0)
        if abs(delta) > 0.05:
            sign = "+" if delta > 0 else "−"
            parts.append(f"produkce {RESOURCE_NAMES[resource].lower()} {sign}{_r1(abs(delta))}/h")
    elif abs(after.get("crop", 0.0) - before.get("crop", 0.0)) > 0.05:
        delta = after["crop"] - before["crop"]
        if delta < 0:
            parts.append(f"spotřeba obilí +{_r1(abs(delta))}/h")
        else:
            parts.append(f"produkce obilí +{_r1(delta)}/h")
    return ", ".join(parts)


def build_night_plan(
    cache: dict[str, dict[str, Any]],
    now: float,
    wake_time: float,
    optimizer_result: dict[str, Any] | None = None,
    last_packet: float | None = None,
) -> dict[str, Any]:
    now = float(now)
    wake = float(wake_time)
    if not math.isfinite(now) or not math.isfinite(wake):
        raise ValueError("Neplatný čas pro noční plán.")
    if wake <= now + 30.0:
        raise ValueError("Čas probuzení musí být alespoň minutu v budoucnosti.")
    if wake - now > MAX_HORIZON_SECONDS + 60.0:
        raise ValueError("Noční plán podporuje horizont nejvýše 24 hodin.")

    own_ids = own_village_ids(cache)
    entities = latest_village_entities(cache, own_ids)
    names: dict[str, str] = {}
    for village_id in own_ids:
        entity = entities.get(village_id) or cache.get(f"Village:{village_id}", {})
        raw_name = data_of(entity).get("name")
        names[village_id] = str(raw_name) if raw_name else f"Vesnice {village_id}"

    issues: list[str] = []
    if last_packet is not None and now - float(last_packet) > 900:
        issues.append("Data ze hry jsou starší než 15 minut. Plán může být zastaralý; obnov hru a počkej na nový paket.")
    if not own_ids:
        return _empty_plan(now, wake, ["Zatím nejsou k dispozici vlastní vesnice ze hry."], last_packet)

    incoming_events = _incoming_trade_events(cache, now, wake, own_ids)
    incoming_by_village: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in incoming_events:
        incoming_by_village[event["village_id"]].append(event)

    if optimizer_result is None:
        try:
            optimizer_result = optimizer_from_state(cache, now)
        except Exception as exc:  # The night plan must still work without optimizer data.
            issues.append(f"Doporučení staveb se nepodařilo spočítat: {type(exc).__name__}: {exc}")
            optimizer_result = {}
    next_recs: dict[str, dict[str, Any]] = {}
    for item in list(_as_dict(optimizer_result).get("next_recommendations") or []):
        if isinstance(item, dict) and item.get("village_id") is not None:
            next_recs[str(item["village_id"])] = item

    grouped = _grouped_buildings(cache)
    vdata: dict[str, dict[str, Any]] = {}
    skipped: dict[str, dict[str, Any]] = {}
    for village_id in sorted(own_ids, key=lambda item: (names[item].casefold(), item)):
        entity = entities.get(village_id)
        raw_data = data_of(entity or {})
        position = coordinates(raw_data)
        entry = {
            "id": village_id,
            "name": names[village_id],
            "x": position[0] if position else None,
            "y": position[1] if position else None,
        }
        if entity is None:
            reason = "Chybí úplná entita vesnice (zásoby, produkce a kapacity)."
            issues.append(f"{names[village_id]}: {reason}")
            skipped[village_id] = {**entry, "reason": reason}
            continue
        try:
            buildings = complete_building_records(cache, village_id, grouped)
            sim = VillageSimulation(
                village_id, entity, buildings, cache.get(f"BuildingQueue:{village_id}", {}), now,
                hero_flat_production(cache, village_id, raw_data.get("playerId")),
            )
        except ValueError as exc:
            reason = str(exc)
            issues.append(f"{names[village_id]}: {reason}")
            skipped[village_id] = {**entry, "reason": reason}
            continue
        building_map: dict[int, dict[str, Any]] = {}
        for record in buildings:
            slot = integer(record.get("locationId"))
            if slot is not None:
                building_map[slot] = record
        waiting_actual, waiting_issue = _waiting_loop_item(cache, village_id, sim, building_map, now)
        if waiting_issue:
            issues.append(f"{names[village_id]}: {waiting_issue}")
        active_events = _active_events(sim, building_map)
        trades = incoming_by_village.get(village_id, [])
        merchant = _merchant_info(cache, village_id)
        baseline = _simulate_village(sim, now, wake, trades, [], [], waiting_actual)
        vdata[village_id] = {
            "id": village_id,
            "name": names[village_id],
            "x": entry["x"],
            "y": entry["y"],
            "sim": sim,
            "entity": entity,
            "buildings": building_map,
            "merchants": merchant,
            "waiting_actual": waiting_actual,
            "waiting_suggestion": None,
            "plan_waiting": waiting_actual,
            "active_events": active_events,
            "incoming_trades": trades,
            "baseline": baseline,
            "with_plan": None,
            "outgoing_shipments": [],
            "incoming_shipments": [],
        }

    # Villages with a free waiting-loop slot get a suggestion based on the best
    # optimizer recommendation. It is only included when it can really start
    # before wake-up with the current resources.
    for village_id, village in vdata.items():
        if village["waiting_actual"] is not None:
            continue
        queue_data = _as_dict(data_of(cache.get(f"BuildingQueue:{village_id}", {})))
        free_slots = _as_dict(queue_data.get("freeSlots"))
        free_waiting = integer(free_slots.get("4", free_slots.get(4, 0))) or 0
        if free_waiting <= 0:
            continue
        candidate = _suggestion_waiting_item(village_id, next_recs.get(village_id), village["buildings"])
        if candidate is None:
            continue
        probe = _simulate_village(village["sim"], now, wake, village["incoming_trades"], [], [], candidate)
        if probe["waiting_start"] is not None:
            village["waiting_suggestion"] = candidate
            village["plan_waiting"] = candidate

    allocation = _allocate_shipments(vdata, now, wake)
    shipments = allocation["shipments"]
    for village_id, village in vdata.items():
        outgoing = [
            {"resources": shipment["resources"]}
            for shipment in shipments if shipment["source_id"] == village_id
        ]
        incoming = [
            {"time": shipment["arrival_time"], "resources": shipment["resources"], "shipment_id": shipment["id"]}
            for shipment in shipments if shipment["destination_id"] == village_id
        ]
        village["with_plan"] = _simulate_village(
            village["sim"], now, wake, village["incoming_trades"], outgoing, incoming, village["plan_waiting"],
        )
        village["outgoing_shipments"] = [shipment["id"] for shipment in shipments if shipment["source_id"] == village_id]
        village["incoming_shipments"] = [shipment["id"] for shipment in shipments if shipment["destination_id"] == village_id]

    return _compose_plan(
        cache, now, wake, own_ids, names, vdata, skipped, allocation, next_recs,
        optimizer_result, issues, last_packet,
    )


def _resources_text(resources: dict[str, float]) -> str:
    parts = [
        f"{_fmt_amount(value)} {RESOURCE_NAMES[key].lower()}"
        for key, value in resources.items() if key in RESOURCE_NAMES and (number(value) or 0) >= 0.5
    ]
    return ", ".join(parts) if parts else "bez surovin"


def _fmt_duration(seconds: float) -> str:
    total = max(0, int(round(seconds / 60.0)))
    hours, minutes = divmod(total, 60)
    if hours and minutes:
        return f"{hours} h {minutes} min"
    if hours:
        return f"{hours} h"
    return f"{minutes} min"


def _empty_plan(now: float, wake: float, issues: list[str], last_packet: float | None) -> dict[str, Any]:
    return {
        "version": 1,
        "status": "insufficient_data",
        "generated_at": now,
        "wake_time": wake,
        "wake_clock": _clock(wake),
        "duration_seconds": _r0(wake - now),
        "data_stale": bool(last_packet is not None and now - float(last_packet) > 900),
        "summary": {
            "villages_total": 0, "analyzed": 0,
            "loss_without_action": {key: 0 for key in RESOURCE_KEYS},
            "loss_with_plan": {key: 0 for key in RESOURCE_KEYS},
            "saved": {key: 0 for key in RESOURCE_KEYS},
            "saved_total": 0, "baseline_lost_total": 0, "plan_lost_total": 0,
            "overflow_risk_count": 0, "resolved_overflow_count": 0, "residual_overflow_count": 0,
            "shipments_count": 0, "merchants_used": 0, "overflow_shipments": 0, "crop_rescue_shipments": 0,
            "crop_rescued_total": 0, "buildings_completing": 0, "waiting_loops_expected": 0,
            "waiting_suggestions": 0, "crop_shortages": 0, "risk_level": "calm",
        },
        "shipments": [],
        "before_sleep": [],
        "timeline": [],
        "morning": [],
        "villages": [],
        "risks_without_action": [],
        "residual_risks": [],
        "waiting_loops": [],
        "issues": issues,
        "limitations": LIMITATIONS,
    }


def _compose_plan(
    cache: dict[str, dict[str, Any]],
    now: float,
    wake: float,
    own_ids: set[str],
    names: dict[str, str],
    vdata: dict[str, dict[str, Any]],
    skipped: dict[str, dict[str, Any]],
    allocation: dict[str, Any],
    next_recs: dict[str, dict[str, Any]],
    optimizer_result: dict[str, Any],
    issues: list[str],
    last_packet: float | None,
) -> dict[str, Any]:
    shipments = allocation["shipments"]
    free_finish_now = _free_finish_items(cache, names, own_ids, now, now)
    free_finish_wake = _free_finish_items(cache, names, own_ids, now, wake)
    village_statuses = {
        str(item.get("village_id")): item
        for item in list(_as_dict(optimizer_result).get("village_statuses") or [])
        if isinstance(item, dict)
    }

    before_sleep: list[dict[str, Any]] = []
    timeline_raw: list[dict[str, Any]] = []
    morning_raw: list[dict[str, Any]] = []
    villages_out: list[dict[str, Any]] = []
    risks_without_action: list[dict[str, Any]] = []
    residual_risks: list[dict[str, Any]] = []
    waiting_loops_summary: list[dict[str, Any]] = []
    baseline_totals = {key: 0.0 for key in RESOURCE_KEYS}
    plan_totals = {key: 0.0 for key in RESOURCE_KEYS}
    buildings_completing = 0

    def add_timeline(moment: float, kind: str, severity: str, village_id: str | None, village_name: str | None,
                     title: str, detail: str, order: int = 50, **extra: Any) -> None:
        timeline_raw.append({
            "time": round(float(moment), 1), "kind": kind, "severity": severity,
            "village_id": village_id, "village_name": village_name,
            "title": title, "detail": detail, "_order": order, **extra,
        })

    def add_morning(kind: str, severity: str, village_id: str | None, village_name: str | None,
                    title: str, detail: str, **extra: Any) -> None:
        morning_raw.append({
            "kind": kind, "severity": severity, "village_id": village_id,
            "village_name": village_name, "title": title, "detail": detail, **extra,
        })

    # Per-village forecast, waiting-loop info and local overnight events.
    for village_id, village in vdata.items():
        base = village["baseline"]
        plan = village["with_plan"]
        name = village["name"]
        waiting_actual = village["waiting_actual"]
        waiting_suggestion = village["waiting_suggestion"]
        waiting_plan = village["plan_waiting"]
        wait_start = plan["waiting_start"]
        wait_finish = plan["waiting_finish"]

        resources_out: dict[str, dict[str, Any]] = {}
        for key in RESOURCE_KEYS:
            base_wake = base["wake"]["storage"][key]
            plan_wake = plan["wake"]["storage"][key]
            base_cap = base["wake"]["capacities"][key]
            plan_cap = plan["wake"]["capacities"][key]
            plan_rate = plan["wake"]["rates"][key]
            loss_without = base["loss"][key]
            loss_plan = plan["loss"][key]
            overflow_after = None
            if plan_cap > 0.0 and plan_rate > EPSILON:
                if plan_wake >= plan_cap - 1.0:
                    overflow_after = 0.0
                else:
                    overflow_after = (plan_cap - plan_wake) / plan_rate * 3600.0
            sent = sum(float(shipment["resources"].get(key, 0)) for shipment in shipments if shipment["source_id"] == village_id)
            received_planned = sum(float(shipment["resources"].get(key, 0)) for shipment in shipments if shipment["destination_id"] == village_id)
            received_trades = sum(
                float(event["resources"].get(key, 0)) for event in village["incoming_trades"]
                if number(event.get("arrival_time")) is not None and number(event["arrival_time"]) <= wake
            )
            resources_out[key] = {
                "start": _r0(base["now_state"]["storage"][key]),
                "rate": _r1(base["now_state"]["rates"][key]),
                "capacity": _r0(base["now_state"]["capacities"][key]),
                "wake_amount": _r0(plan_wake),
                "wake_capacity": _r0(plan_cap),
                "wake_rate": _r1(plan_rate),
                "baseline_wake_amount": _r0(base_wake),
                "baseline_wake_capacity": _r0(base_cap),
                "loss_without_action": _r0(loss_without),
                "loss_with_plan": _r0(loss_plan),
                "saved": _r0(max(0.0, loss_without - loss_plan)),
                "first_overflow_time": _first_episode_time(base, key),
                "overflow_end_time": _last_episode_end(base, key),
                "first_overflow_with_plan_time": _first_episode_time(plan, key),
                "sent": _r0(sent),
                "received": _r0(received_planned),
                "incoming_trades": _r0(received_trades),
                "depletion_time": plan["depletion_time"][key],
                "depletion_time_without_action": base["depletion_time"][key],
                "overflow_after_wake_seconds": None if overflow_after is None else _r1(overflow_after),
                "raw_final_without_action": _r0(base_wake - base["deficit"][key]),
            }
            baseline_totals[key] += loss_without
            plan_totals[key] += loss_plan
            if loss_without > 1.0:
                risks_without_action.append({
                    "village_id": village_id, "village_name": name, "resource": key,
                    "loss": _r0(loss_without), "first_overflow_time": _first_episode_time(base, key),
                    "overflow_end_time": _last_episode_end(base, key),
                    "baseline_wake_amount": _r0(base_wake), "wake_capacity": _r0(base_cap),
                })
            if loss_plan > 1.0:
                residual_risks.append({
                    "village_id": village_id, "village_name": name, "resource": key,
                    "loss": _r0(loss_plan), "first_overflow_time": _first_episode_time(plan, key),
                    "baseline_loss": _r0(loss_without),
                })

        queue_free_at_wake = max(
            [wake] + [entry["time"] for entry in village["active_events"] if entry["time"] > wake + 1e-6]
        )
        waiting_info: dict[str, Any] | None = None
        waiting_source = waiting_plan or waiting_actual or waiting_suggestion
        if waiting_source is not None:
            is_suggestion = waiting_source.get("source") == "waiting_loop_suggestion"
            actual_present = waiting_actual is not None
            status = "expected"
            eta_after_wake = None
            if waiting_plan is None or wait_start is None:
                status = "waiting_for_resources"
                eta_after_wake = _estimate_start_after_wake(plan["wake"], waiting_source, queue_free_at_wake, wake)
            elif is_suggestion:
                status = "suggested_auto_start"
            waiting_info = {
                "present": actual_present,
                "source": "suggestion" if is_suggestion else "queue",
                "slot": waiting_source.get("slot"),
                "building_type": waiting_source.get("building_type"),
                "building_name": waiting_source.get("name"),
                "target_level": waiting_source.get("target_level"),
                "costs": {key: _r0(waiting_source["costs"].get(key, 0.0)) for key in RESOURCE_KEYS},
                "build_seconds": _r0(waiting_source.get("build_seconds", 0)),
                "start_time": wait_start,
                "finish_time": wait_finish,
                "status": status,
                "after_wake_start_estimate": eta_after_wake if status == "waiting_for_resources" else None,
            }
            if waiting_plan is not None or is_suggestion:
                waiting_loops_summary.append({
                    "village_id": village_id, "village_name": name, **waiting_info,
                })

        queue_events_out: list[dict[str, Any]] = []
        for entry in village["active_events"]:
            if entry["time"] <= now + 1e-6:
                continue
            before_rates, after_rates = _rates_around(plan, entry["time"])
            effect_text = _event_effect_text(entry["event"], before_rates, after_rates)
            queue_events_out.append({
                "time": entry["time"], "slot": entry["slot"], "building_type": entry["building_type"],
                "building_name": entry["name"], "target_level": entry["target_level"],
                "effect": effect_text, "within_horizon": entry["time"] <= wake + 1e-6,
            })
            if entry["time"] <= wake + 1e-6:
                buildings_completing += 1
                title = f"Dokončí se {entry['name']} {max(0, entry['target_level'] - 1)} → {entry['target_level']}"
                detail = f"{name}"
                if effect_text:
                    detail += f" · {effect_text}"
                add_timeline(entry["time"], "building_complete", "info", village_id, name, title, detail, order=10,
                             slot=entry["slot"], target_level=entry["target_level"], effect=effect_text)

        # Waiting loop timeline events.
        if waiting_plan is not None and wait_start is not None:
            is_suggestion = waiting_plan.get("source") == "waiting_loop_suggestion"
            level_from = max(0, int(waiting_plan["target_level"]) - 1)
            level_to = int(waiting_plan["target_level"])
            title = f"Spustí se {waiting_plan['name']} {level_from} → {level_to} (Vyčkávací smyčka)"
            detail = f"{name} · automaticky zaplatí {_resources_text(waiting_plan['costs'])}"
            if wait_finish is not None and wait_finish > wake + 1e-6:
                detail += f" · dokončení po probuzení v {_day_clock(wait_finish, wake)}"
            add_timeline(wait_start, "waiting_start", "info", village_id, name, title, detail, order=15,
                         slot=waiting_plan.get("slot"), target_level=level_to, expected=True,
                         suggested=is_suggestion, cost={key: _r0(value) for key, value in waiting_plan["costs"].items()},
                         finish_time=wait_finish)
            if wait_finish is not None and wait_finish <= wake + 1e-6:
                before_rates, after_rates = _rates_around(plan, wait_finish)
                effect_text = _event_effect_text(waiting_plan["effects"], before_rates, after_rates)
                detail_done = f"{name}" + (f" · {effect_text}" if effect_text else "")
                add_timeline(wait_finish, "waiting_complete", "info", village_id, name,
                             f"Dokončí se {waiting_plan['name']} {level_from} → {level_to}", detail_done,
                             order=25, slot=waiting_plan.get("slot"), target_level=level_to, effect=effect_text)

        village["_composed"] = {
            "resources": resources_out,
            "waiting": waiting_info,
            "queue_events": queue_events_out,
        }

        # Existing incoming trades.
        for event in village["incoming_trades"]:
            arrival = number(event.get("arrival_time"))
            if arrival is None or arrival > wake + 1e-6:
                continue
            add_timeline(
                arrival, "trade_arrival", "info", village_id, name,
                f"Přijde zásilka do {name}", f"{_resources_text(event['resources'])} · pohyb {event.get('movement_id')}",
                order=40, resources={key: _r0(value) for key, value in event["resources"].items()},
                movement_id=event.get("movement_id"),
            )

        # Residual overflow / crop depletion in the planned scenario.
        for key in RESOURCE_KEYS:
            loss_plan = plan["loss"][key]
            if loss_plan > 1.0:
                first = _first_episode_time(plan, key)
                baseline_loss = base["loss"][key]
                add_timeline(
                    first if first is not None else now, "overflow", "warning", village_id, name,
                    f"Přeteče {RESOURCE_NAMES[key].lower()} · {name}",
                    f"Zůstává ztráta cca {_fmt_amount(loss_plan)} (bez plánu {_fmt_amount(baseline_loss)}).",
                    order=60, resource=key, loss=_r0(loss_plan),
                )
            depletion = plan["depletion_time"][key]
            if depletion is not None and depletion <= wake + 1e-6:
                add_timeline(
                    depletion, "crop_depletion", "critical", village_id, name,
                    f"Dojde obilí · {name}", f"{RESOURCE_NAMES[key]} dojde kolem {_clock(depletion)}.",
                    order=70, resource=key,
                )

    # Shipments: timeline and before-sleep actions.
    for shipment in shipments:
        add_timeline(
            now, "transport_departure", "action", shipment["source_id"], shipment["source_name"],
            f"Odeslat zásilku {shipment['source_name']} → {shipment['destination_name']}",
            f"{_resources_text(shipment['resources'])} · {shipment['merchants']} obch. · {shipment['reason']}",
            order=5, shipment_id=shipment["id"], resources=shipment["resources"],
            merchants=shipment["merchants"], arrival_time=shipment["arrival_time"],
            return_time=shipment["return_time"], priority=shipment["priority"],
        )
        if shipment["arrival_time"] <= wake + 1e-6:
            add_timeline(
                shipment["arrival_time"], "transport_arrival", "info",
                shipment["destination_id"], shipment["destination_name"],
                f"Dorazí zásilka → {shipment['destination_name']}",
                f"Z {shipment['source_name']}: {_resources_text(shipment['resources'])} · {shipment['merchants']} obch.",
                order=45, shipment_id=shipment["id"], resources=shipment["resources"],
            )

    for item in free_finish_now:
        before_sleep.append({
            "type": "free_finish",
            "priority": "high",
            "village_id": item["village_id"],
            "village_name": item["village_name"],
            "slot": item["slot"],
            "building_type": item["building_type"],
            "building_name": item["building_name"],
            "finish_time": item["finish_time"],
            "time_free": _r0(item["time_free"]),
            "seconds_left": _r1(item["seconds_left"]),
            "message": (
                f"{item['village_name']}: {item['building_name']} dokončí v {_clock(item['finish_time'])} "
                f"(zbývá {_fmt_duration(item['seconds_left'])}). Dokonči ho zdarma a uvolni frontu."
            ),
        })
    for shipment in shipments:
        before_sleep.append(dict(shipment))

    for village_id, village in vdata.items():
        suggestion = village["waiting_suggestion"]
        plan = village["with_plan"]
        if suggestion is None or plan["waiting_start"] is None:
            continue
        start = plan["waiting_start"]
        finish = plan["waiting_finish"]
        level_from = max(0, int(suggestion["target_level"]) - 1)
        level_to = int(suggestion["target_level"])
        when = "hned" if start <= now + 90 else f"kolem {_day_clock(start, now)}"
        message = (
            f"{village['name']}: přidej {suggestion['name']} {level_from} → {level_to} do Vyčkávací smyčky — "
            f"spustí se automaticky {when} ({_resources_text(suggestion['costs'])})."
        )
        if finish is not None:
            message += f" Dokončení {_day_clock(finish, now)}."
        before_sleep.append({
            "type": "waiting_loop_add",
            "priority": "normal",
            "village_id": village_id,
            "village_name": village["name"],
            "slot": suggestion["slot"],
            "building_type": suggestion["building_type"],
            "building_name": suggestion["name"],
            "target_level": level_to,
            "costs": {key: _r0(value) for key, value in suggestion["costs"].items()},
            "expected_start": start,
            "expected_finish": finish,
            "message": message,
        })

    for village_id, village in vdata.items():
        if village["waiting_actual"] is not None or village["waiting_suggestion"] is not None:
            continue
        if any(entry["time"] > now + 1e-6 for entry in village["active_events"]):
            continue
        recommendation = next_recs.get(village_id)
        if not recommendation:
            continue
        costs = {key: max(0.0, number(_as_dict(recommendation.get("costs")).get(key)) or 0.0) for key in RESOURCE_KEYS}
        now_state = village["baseline"]["now_state"]
        affordable = all(
            now_state["storage"][key] >= costs[key] - EPSILON
            and (now_state["capacities"][key] <= 0.0 or costs[key] <= now_state["capacities"][key] + EPSILON)
            for key in RESOURCE_KEYS
        )
        if not affordable:
            continue
        queued_level = integer(recommendation.get("queued_level")) or 0
        target_level = integer(recommendation.get("target_level")) or queued_level + 1
        building_name = str(recommendation.get("building_name") or "Stavba")
        before_sleep.append({
            "type": "start_build_now",
            "priority": "normal",
            "village_id": village_id,
            "village_name": village["name"],
            "slot": integer(recommendation.get("slot")),
            "building_type": integer(recommendation.get("building_type")),
            "building_name": building_name,
            "queued_level": queued_level,
            "target_level": target_level,
            "costs": {key: _r0(value) for key, value in costs.items()},
            "expected_finish": now + float(number(recommendation.get("build_seconds")) or 0.0),
            "message": (
                f"{village['name']}: stavební fronta je volná. Spusť {building_name} "
                f"{queued_level} → {target_level} ({_resources_text(costs)})."
            ),
        })

    for village_id, village in vdata.items():
        actual = village["waiting_actual"]
        plan = village["with_plan"]
        if actual is None or plan["waiting_start"] is None:
            continue
        start = plan["waiting_start"]
        finish = plan["waiting_finish"]
        level_from = max(0, int(actual["target_level"]) - 1)
        level_to = int(actual["target_level"])
        finish_text = f"dokončení {_day_clock(finish, now)}" if finish is not None else ""
        before_sleep.append({
            "type": "waiting_loop_auto",
            "priority": "info",
            "village_id": village_id,
            "village_name": village["name"],
            "slot": actual["slot"],
            "building_name": actual["name"],
            "target_level": level_to,
            "expected_start": start,
            "expected_finish": finish,
            "message": (
                f"{village['name']}: Vyčkávací smyčka automaticky spustí {actual['name']} "
                f"{level_from} → {level_to} v {_clock(start)} ({_resources_text(actual['costs'])}); {finish_text}."
            ),
        })

    for index, item in enumerate(before_sleep, 1):
        item["order"] = index

    crop_shortage_count = 0
    for village_id, village in vdata.items():
        name = village["name"]
        base = village["baseline"]
        plan = village["with_plan"]
        wake_state = plan["wake"]
        wait_start = plan["waiting_start"]
        wait_finish = plan["waiting_finish"]
        waiting_actual = village["waiting_actual"]
        waiting_suggestion = village["waiting_suggestion"]
        waiting_plan = village["plan_waiting"]

        for key in RESOURCE_KEYS:
            loss_plan = plan["loss"][key]
            loss_without = base["loss"][key]
            if loss_plan > 1.0:
                add_morning(
                    "overflow_residual", "warning", village_id, name,
                    f"Přes noc přeteklo: {RESOURCE_NAMES[key]}",
                    f"{name}: odhad ztráta {_fmt_amount(loss_plan)} (bez plánu {_fmt_amount(loss_without)}). "
                    "Po probuzení zkontroluj sklad a obchodníky.",
                    resource=key, loss=_r0(loss_plan),
                )
            if key == "crop":
                continue
            capacity = wake_state["capacities"][key]
            amount = wake_state["storage"][key]
            rate = wake_state["rates"][key]
            if capacity > 0.0 and rate > EPSILON:
                if amount >= capacity - 1.0:
                    add_morning(
                        "storage_full", "warning", village_id, name,
                        f"Sklad je plný: {RESOURCE_NAMES[key]}",
                        f"{name}: po probuzení je sklad na {_fmt_amount(capacity)} a dál roste. "
                        "Hned pošli přebytek nebo spusť stavbu.",
                        resource=key,
                    )
                else:
                    eta = (capacity - amount) / rate * 3600.0
                    if eta <= 7200.0:
                        add_morning(
                            "overflow_soon", "warning", village_id, name,
                            f"Přeteče za {_fmt_duration(eta)}: {RESOURCE_NAMES[key]}",
                            f"{name}: sklad se naplní kolem {_day_clock(wake + eta, wake)}.",
                            resource=key, seconds=eta,
                        )

        crop_amount = wake_state["storage"]["crop"]
        crop_rate = wake_state["rates"]["crop"]
        crop_depletion = plan["depletion_time"]["crop"]
        if crop_depletion is not None and crop_depletion <= wake + 1e-6:
            crop_shortage_count += 1
            add_morning(
                "crop_depleted", "critical", village_id, name, "Obilí došlo",
                f"{name}: obilí došlo kolem {_clock(crop_depletion)}. Po probuzení zkontroluj zásoby a úkoly.",
                time=crop_depletion,
            )
        elif crop_rate < -EPSILON and crop_amount < (-crop_rate) * 2.0:
            crop_shortage_count += 1
            eta = crop_amount / (-crop_rate) * 3600.0
            add_morning(
                "crop_low", "warning", village_id, name, "Obilí brzy dojde",
                f"{name}: při spotřebě {_r1(crop_rate)}/h vydrží obilí zhruba {_fmt_duration(eta)} od {_clock(wake)}.",
                seconds=eta,
            )

        active_after_wake = [entry for entry in village["active_events"] if entry["time"] > wake + 1e-6]
        waiting_running = waiting_plan is not None and wait_start is not None and wait_finish is not None and wait_finish > wake + 1e-6
        waiting_completed = waiting_plan is not None and wait_start is not None and wait_finish is not None and wait_finish <= wake + 1e-6
        if waiting_running:
            level_from = max(0, int(waiting_plan["target_level"]) - 1)
            level_to = int(waiting_plan["target_level"])
            add_morning(
                "queue_busy", "info", village_id, name,
                f"Fronta běží: {waiting_plan['name']} {level_from} → {level_to}",
                f"{name}: dokončení {_day_clock(wait_finish, wake)}. Spuštěno automaticky z Vyčkávací smyčky.",
                finish_time=wait_finish,
            )
        elif active_after_wake:
            entry = min(active_after_wake, key=lambda item: item["time"])
            level_from = max(0, int(entry["target_level"]) - 1)
            level_to = int(entry["target_level"])
            add_morning(
                "queue_busy", "info", village_id, name,
                f"Fronta běží: {entry['name']} {level_from} → {level_to}",
                f"{name}: dokončení {_day_clock(entry['time'], wake)}.",
                finish_time=entry["time"],
            )
        elif waiting_completed:
            level_from = max(0, int(waiting_plan["target_level"]) - 1)
            level_to = int(waiting_plan["target_level"])
            add_morning(
                "waiting_done", "info", village_id, name,
                f"Hotovo z Vyčkávací smyčky: {waiting_plan['name']} {level_from} → {level_to}",
                f"{name}: fronta je volná. Další doporučení se přepočítá po nových datech ze hry.",
            )
        elif waiting_plan is not None and wait_start is None:
            level_from = max(0, int(waiting_plan["target_level"]) - 1)
            level_to = int(waiting_plan["target_level"])
            eta = _estimate_start_after_wake(wake_state, waiting_plan, wake, wake)
            detail = f"{name}: během noci se nespustila ({_resources_text(waiting_plan['costs'])})."
            if eta is not None:
                detail += f" Odhad startu po probuzení {_day_clock(eta, wake)}."
            else:
                detail += " Suroviny zatím nebudou stačit."
            add_morning(
                "waiting_pending", "info", village_id, name,
                f"Vyčkávací smyčka čeká: {waiting_plan['name']} {level_from} → {level_to}",
                detail,
            )
        elif waiting_actual is None and waiting_suggestion is None:
            recommendation = next_recs.get(village_id)
            if recommendation:
                costs = {
                    key: max(0.0, number(_as_dict(recommendation.get("costs")).get(key)) or 0.0)
                    for key in RESOURCE_KEYS
                }
                affordable = all(
                    wake_state["storage"][key] >= costs[key] - EPSILON
                    and (wake_state["capacities"][key] <= 0.0 or costs[key] <= wake_state["capacities"][key] + EPSILON)
                    for key in RESOURCE_KEYS
                )
                queued_level = integer(recommendation.get("queued_level")) or 0
                target_level = integer(recommendation.get("target_level")) or queued_level + 1
                building_name = str(recommendation.get("building_name") or "Stavba")
                if affordable:
                    add_morning(
                        "start_build", "action", village_id, name,
                        f"Spusť {building_name} {queued_level} → {target_level}",
                        f"{name}: fronta je volná a suroviny máš připravené ({_resources_text(costs)}).",
                        building_name=building_name, target_level=target_level,
                        costs={key: _r0(value) for key, value in costs.items()},
                    )
                else:
                    eta = _estimate_start_after_wake(wake_state, {"costs": costs}, wake, wake)
                    detail = f"{name}: fronta je volná. Doporučená stavba {building_name} {queued_level} → {target_level} "
                    if eta is not None:
                        detail += f"bude možná přibližně v {_day_clock(eta, wake)}."
                    else:
                        detail += "zatím nemá dost surovin."
                    add_morning("queue_idle", "info", village_id, name, f"Volná stavební fronta · {name}", detail)

    for item in free_finish_wake:
        remaining = max(0.0, item["finish_time"] - wake)
        add_morning(
            "free_finish", "action", item["village_id"], item["village_name"],
            f"Dokonči zdarma: {item['building_name']}",
            f"{item['village_name']}: stavba dokončí v {_clock(item['finish_time'])} "
            f"(po probuzení zbývá {_fmt_duration(remaining)}). Okamžité dokončení zdarma ji uvolní hned.",
            finish_time=item["finish_time"], time_free=_r0(item["time_free"]),
        )

    for shipment in shipments:
        if shipment["arrival_time"] > wake + 1e-6:
            add_morning(
                "transport_arriving", "info", shipment["destination_id"], shipment["destination_name"],
                f"Dorazí zásilka z {shipment['source_name']}",
                f"V {_day_clock(shipment['arrival_time'], wake)} dorazí do {shipment['destination_name']} "
                f"{_resources_text(shipment['resources'])} ({shipment['merchants']} obch.).",
                shipment_id=shipment["id"], arrival_time=shipment["arrival_time"],
            )
        if shipment["return_time"] > wake + 1e-6:
            add_morning(
                "merchants_return", "info", shipment["source_id"], shipment["source_name"],
                f"Obchodníci se vrátí v {_day_clock(shipment['return_time'], wake)}",
                f"{shipment['source_name']}: {shipment['merchants']} obchodníků ze zásilky do "
                f"{shipment['destination_name']}.",
                shipment_id=shipment["id"], return_time=shipment["return_time"],
            )

    saved = {key: max(0.0, baseline_totals[key] - plan_totals[key]) for key in RESOURCE_KEYS}
    baseline_lost_total = sum(baseline_totals.values())
    plan_lost_total = sum(plan_totals.values())
    saved_total = sum(saved.values())
    residual_keys = {(item["village_id"], item["resource"]) for item in residual_risks}
    resolved_count = sum(
        1 for item in risks_without_action if (item["village_id"], item["resource"]) not in residual_keys
    )
    overflow_shipments = [item for item in shipments if item["type"] == "overflow"]
    rescue_shipments = [item for item in shipments if item["type"] == "crop_rescue"]
    crop_rescued_total = sum(
        float(_as_dict(item.get("rescued")).get("crop", 0.0)) for item in shipments
    )
    actual_waiting_expected = sum(
        1 for village in vdata.values()
        if village["waiting_actual"] is not None and village["with_plan"]["waiting_start"] is not None
    )
    suggestions_expected = sum(
        1 for village in vdata.values()
        if village["waiting_suggestion"] is not None and village["with_plan"]["waiting_start"] is not None
    )
    critical_morning = any(item["severity"] == "critical" for item in morning_raw)
    if allocation["unresolved_crop"] or critical_morning or any(
        village["with_plan"]["depletion_time"]["crop"] is not None for village in vdata.values()
    ):
        risk_level = "critical"
    elif baseline_lost_total > 1.0 or residual_risks:
        risk_level = "warning"
    else:
        risk_level = "calm"

    for item in allocation["unresolved_crop"]:
        issues.append(
            f"{item['village_name']}: nepodařilo se naplánovat dost obilí pro doplnění "
            f"(chybí {_fmt_amount(item['missing'])})."
        )

    if baseline_lost_total > 1.0:
        wake_detail = (
            f"Bez zásahu by přes noc přeteklo cca {_fmt_amount(baseline_lost_total)} surovin; "
            f"plán zachrání cca {_fmt_amount(saved_total)}."
        )
    else:
        wake_detail = "Během noci by nemělo nic přetéct."
    add_timeline(wake, "wake", "info", None, None, f"Probuzení v {_clock(wake)}", wake_detail, order=90)

    timeline_raw.sort(key=lambda item: (item["time"], item["_order"], (item["village_name"] or "").casefold(), item["title"]))
    timeline: list[dict[str, Any]] = []
    for index, item in enumerate(timeline_raw, 1):
        entry = {key: value for key, value in item.items() if not key.startswith("_")}
        entry["id"] = f"ev-{index}"
        timeline.append(entry)
    morning_raw.sort(key=lambda item: (
        SEVERITY_ORDER.get(item["severity"], 9), item["kind"],
        (item["village_name"] or "").casefold(), item["title"],
    ))
    morning: list[dict[str, Any]] = []
    for index, item in enumerate(morning_raw, 1):
        morning.append({**item, "id": f"morning-{index}"})

    for village_id, village in sorted(vdata.items(), key=lambda pair: (pair[1]["name"].casefold(), pair[0])):
        composed = village["_composed"]
        recommendation = next_recs.get(village_id)
        next_out = None
        if recommendation:
            next_out = {
                "building_name": recommendation.get("building_name"),
                "slot": recommendation.get("slot"),
                "queued_level": recommendation.get("queued_level"),
                "target_level": recommendation.get("target_level"),
                "costs": recommendation.get("costs"),
                "start_time": recommendation.get("start_time"),
                "finish_time": recommendation.get("finish_time"),
            }
        villages_out.append({
            "id": village_id,
            "name": village["name"],
            "x": village["x"],
            "y": village["y"],
            "status": "calculated",
            "reason": None,
            "merchants": village["merchants"],
            "resources": composed["resources"],
            "waiting_loop": composed["waiting"],
            "queue_events": composed["queue_events"],
            "incoming_trades": [
                {
                    "movement_id": event["movement_id"],
                    "arrival_time": event["arrival_time"],
                    "resources": {key: _r0(value) for key, value in event["resources"].items()},
                }
                for event in village["incoming_trades"]
            ],
            "shipments_out": village["outgoing_shipments"],
            "shipments_in": village["incoming_shipments"],
            "next_recommendation": next_out,
        })
    for village_id, entry in skipped.items():
        villages_out.append({
            "id": village_id, "name": entry["name"], "x": entry.get("x"), "y": entry.get("y"),
            "status": "insufficient_data", "reason": entry["reason"], "merchants": None,
            "resources": None, "waiting_loop": None, "queue_events": [], "incoming_trades": [],
            "shipments_out": [], "shipments_in": [], "next_recommendation": None,
        })
    villages_out.sort(key=lambda item: (item["name"].casefold(), item["id"]))

    analyzed = len(vdata)
    total = len(own_ids)
    if analyzed == 0:
        status = "insufficient_data"
    elif analyzed == total and not skipped:
        status = "calculated"
    else:
        status = "partial"
    summary = {
        "villages_total": total,
        "analyzed": analyzed,
        "loss_without_action": {key: _r0(baseline_totals[key]) for key in RESOURCE_KEYS},
        "loss_with_plan": {key: _r0(plan_totals[key]) for key in RESOURCE_KEYS},
        "saved": {key: _r0(saved[key]) for key in RESOURCE_KEYS},
        "saved_total": _r0(saved_total),
        "baseline_lost_total": _r0(baseline_lost_total),
        "plan_lost_total": _r0(plan_lost_total),
        "overflow_risk_count": len(risks_without_action),
        "resolved_overflow_count": resolved_count,
        "residual_overflow_count": len(residual_risks),
        "shipments_count": len(shipments),
        "merchants_used": sum(int(item["merchants"]) for item in shipments),
        "overflow_shipments": len(overflow_shipments),
        "crop_rescue_shipments": len(rescue_shipments),
        "crop_rescued_total": _r0(crop_rescued_total),
        "buildings_completing": buildings_completing,
        "waiting_loops_expected": actual_waiting_expected,
        "waiting_suggestions": suggestions_expected,
        "crop_shortages": crop_shortage_count,
        "risk_level": risk_level,
        "before_sleep_actions": sum(1 for item in before_sleep if item["type"] != "waiting_loop_auto"),
    }
    data_stale = bool(last_packet is not None and now - float(last_packet) > 900)
    return {
        "version": 1,
        "status": status,
        "generated_at": now,
        "wake_time": wake,
        "wake_clock": _clock(wake),
        "duration_seconds": _r0(wake - now),
        "data_stale": data_stale,
        "summary": summary,
        "shipments": shipments,
        "before_sleep": before_sleep,
        "timeline": timeline,
        "morning": morning,
        "villages": villages_out,
        "risks_without_action": risks_without_action,
        "residual_risks": residual_risks,
        "unresolved_crop": allocation["unresolved_crop"],
        "waiting_loops": waiting_loops_summary,
        "issues": issues,
        "limitations": LIMITATIONS,
    }
