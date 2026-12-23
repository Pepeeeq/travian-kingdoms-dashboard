from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from night_plan import MAX_HORIZON_SECONDS, build_night_plan, resolve_wake_time
from optimizer import optimizer_from_state
from transport import build_transports

APP_VERSION = "2.0"


def _bundle_dir() -> Path:
    """Directory with bundled read-only assets (static) for source and frozen exe."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def _data_dir() -> Path:
    """Writable directory next to the exe (or source) where the local database lives."""
    if getattr(sys, "frozen", False):
        override = os.environ.get("TK_DASHBOARD_DATA_DIR")
        return Path(override) if override else Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


RESOURCE_DIR = _bundle_dir()
BASE_DIR = _data_dir()
STATIC_DIR = RESOURCE_DIR / "static"
DB_PATH = Path(os.environ.get("TK_DASHBOARD_DB", str(BASE_DIR / "tk_dashboard.db")))
RESOURCE_KEYS = ("wood", "clay", "iron", "crop")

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
VILLAGE_SCOPED_ENTITIES = {
    "Village", "BuildingQueue", "BuildingCollection", "Merchants",
    "Resources", "Resource", "Storage", "Stock",
}


def normalized_key(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value))
    ascii_text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", ascii_text.lower())


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def number(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, dict):
        for key in ("amount", "value", "current", "count", "total", "production"):
            if key in value:
                return number(value[key], default)
        return default
    if isinstance(value, (list, tuple, set)):
        return default
    try:
        if isinstance(value, str):
            text = value.strip().replace(" ", "").replace(" ", "")
            if not text:
                return default
            if text.count(",") == 1 and "." not in text:
                text = text.replace(",", ".")
            value = text
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def optional_number(value: Any) -> float | None:
    result = number(value, math.nan)
    return None if math.isnan(result) else result


def integer(value: Any, default: int = 0) -> int:
    return int(number(value, default))


def timestamp(value: Any) -> float | None:
    result = optional_number(value)
    if result is None or result <= 0:
        return None
    if result > 100_000_000_000:
        result /= 1000.0
    return result


def pick(data: Any, *keys: str, default: Any = None) -> Any:
    if not isinstance(data, dict):
        return default
    for key in keys:
        if key in data:
            return data[key]
    wanted = {normalized_key(key) for key in keys}
    for key, value in data.items():
        if normalized_key(key) in wanted:
            return value
    return default


def find_value(data: Any, keys: Iterable[str], depth: int = 3) -> Any:
    wanted = tuple(keys)
    if depth < 0 or not isinstance(data, (dict, list)):
        return None
    if isinstance(data, dict):
        marker = object()
        value = pick(data, *wanted, default=marker)
        if value is not marker:
            return value
        values = data.values()
    else:
        values = data
    for child in values:
        if isinstance(child, (dict, list)):
            value = find_value(child, wanted, depth - 1)
            if value is not None:
                return value
    return None


def resource_vector(value: Any) -> tuple[dict[str, float], bool]:
    result = {key: 0.0 for key in RESOURCE_KEYS}
    found = False
    if isinstance(value, (list, tuple)):
        for index, key in enumerate(RESOURCE_KEYS):
            if index < len(value):
                item = optional_number(value[index])
                if item is not None:
                    result[key] = item
                    found = True
        return result, found
    if not isinstance(value, dict):
        return result, False
    normalized = {normalized_key(key): item for key, item in value.items()}
    for index, key in enumerate(RESOURCE_KEYS, 1):
        aliases = RESOURCE_ALIASES[key] | {str(index), f"resource{index}", f"r{index}"}
        for alias in aliases:
            normalized_alias = normalized_key(alias)
            if normalized_alias in normalized:
                item = optional_number(normalized[normalized_alias])
                if item is not None:
                    result[key] = item
                    found = True
                break
    return result, found


def best_resources(data: Any, container_keys: Iterable[str]) -> dict[str, float]:
    candidates: list[Any] = []
    if isinstance(data, dict):
        direct = pick(data, *tuple(container_keys), default=None)
        if direct is not None:
            candidates.append(direct)
        nested = find_value(data, container_keys, 4)
        if nested is not None and nested is not direct:
            candidates.append(nested)
    candidates.append(data)
    for candidate in candidates:
        values, found = resource_vector(candidate)
        if found:
            return values
    return {key: 0.0 for key in RESOURCE_KEYS}


def capacities(data: Any) -> dict[str, float]:
    result = {key: 0.0 for key in RESOURCE_KEYS}
    raw = find_value(
        data,
        ("storageCapacity", "storageCapacities", "capacities", "capacity", "storageLimits"),
        4,
    )
    if isinstance(raw, dict):
        normalized = {normalized_key(key): value for key, value in raw.items()}
        warehouse = None
        granary = None
        for key in ("warehouse", "warehousecapacity", "sklad"):
            if key in normalized:
                warehouse = number(normalized[key])
                break
        for key in ("granary", "granarycapacity", "sypka"):
            if key in normalized:
                granary = number(normalized[key])
                break
        if warehouse is not None or granary is not None:
            base = number(warehouse, 0.0)
            for key in ("wood", "clay", "iron"):
                result[key] = max(0.0, base)
            result["crop"] = max(0.0, number(granary, base))
            return result
    values, found = resource_vector(raw)
    if found:
        return {key: max(0.0, value) for key, value in values.items()}
    if optional_number(raw) is not None:
        return {key: max(0.0, number(raw)) for key in RESOURCE_KEYS}
    warehouse = find_value(data, ("warehouseCapacity", "warehouse"), 2)
    granary = find_value(data, ("granaryCapacity", "granary"), 2)
    if warehouse is not None:
        for key in ("wood", "clay", "iron"):
            result[key] = max(0.0, number(warehouse))
    if granary is not None:
        result["crop"] = max(0.0, number(granary))
    return result


def building_name(building_type: Any) -> str:
    type_id = integer(building_type)
    return BUILDING_NAMES.get(type_id, f"Neznámá budova ({type_id})")


def village_reference(data: Any) -> str | None:
    value = find_value(
        data,
        ("villageId", "villageID", "village_id", "homeVillageId", "currentVillageId"),
        2,
    )
    if isinstance(value, (str, int)) and str(value):
        return str(value)
    village = pick(data, "village", default=None)
    if isinstance(village, dict):
        value = pick(village, "id", "villageId", default=None)
        if value is not None:
            return str(value)
    return None


def movement_endpoint(data: Any, origin: bool) -> str | None:
    keys = (
        ("sourceVillageId", "fromVillageId", "originVillageId", "villageIdStart", "sourceId", "fromId", "originId")
        if origin else
        ("targetVillageId", "toVillageId", "destinationVillageId", "villageIdTarget", "targetId", "toId", "destinationId")
    )
    value = pick(data, *keys, default=None)
    if isinstance(value, (str, int)):
        return str(value)
    nested_keys = ("source", "from", "origin") if origin else ("target", "to", "destination")
    nested = pick(data, *nested_keys, default=None)
    if isinstance(nested, dict):
        value = pick(nested, "villageId", "id", default=None)
        if value is not None:
            return str(value)
    elif isinstance(nested, (str, int)):
        return str(nested)
    return None


def movement_kind(value: Any) -> str:
    text = normalized_key(value)
    if not text:
        return "other"
    if text == "3":
        return "attack"
    if "raid" in text or "loup" in text:
        return "raid"
    if "attack" in text or "siege" in text or "utok" in text:
        return "attack"
    if "reinforce" in text or "support" in text or "posil" in text:
        return "reinforcement"
    if any(part in text for part in ("trade", "merchant", "shipment", "transport", "obchod")):
        return "trade"
    if "return" in text or "navrat" in text:
        return "return"
    if "adventure" in text or "dobrodruz" in text:
        return "adventure"
    if "settle" in text or "osidl" in text:
        return "settle"
    return str(value) if value is not None else "other"


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return str(value)


class IngestPacket(BaseModel):
    model_config = ConfigDict(extra="ignore")

    timestamp: int = Field(gt=0)
    url: str = Field(min_length=1, max_length=16384)
    updatedKeys: list[str] = Field(default_factory=list)
    payload: dict[str, Any] = Field(default_factory=dict)


def merge_full_collection_delta(previous: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    """Apply operation=5 as a delta without discarding the full operation=1 base."""
    merged = copy.deepcopy(previous)
    existing_items = merged.get("cache", [])
    delta_items = delta.get("cache", [])
    if not isinstance(existing_items, list) or not isinstance(delta_items, list):
        return merged
    by_name = {
        str(item.get("name")): index
        for index, item in enumerate(existing_items)
        if isinstance(item, dict) and item.get("name")
    }
    for item in delta_items:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"])
        if name in by_name:
            existing_items[by_name[name]] = item
        else:
            by_name[name] = len(existing_items)
            existing_items.append(item)
    merged["cache"] = existing_items
    merged["operation"] = 1
    return merged


def upsert_cache_entity(
    cache: dict[str, dict[str, Any]], name: str, data: Any, updated_at: float
) -> bool:
    """Merge partial entities while preserving the newest values and raw collections."""
    safe_data = json_safe(data)
    existing = cache.get(name)
    if existing:
        previous_time = number(existing.get("updated_at"))
        previous_data = existing.get("data")
        if name.startswith("Collection:"):
            if updated_at < previous_time:
                return False
            if (
                integer(as_dict(safe_data).get("operation")) == 5
                and integer(as_dict(previous_data).get("operation")) == 1
            ):
                merged_data = merge_full_collection_delta(as_dict(previous_data), as_dict(safe_data))
            else:
                merged_data = safe_data
        elif isinstance(previous_data, dict) and isinstance(safe_data, dict):
            if updated_at >= previous_time:
                merged_data = {**previous_data, **safe_data}
            else:
                merged_data = {**safe_data, **previous_data}
        else:
            if updated_at < previous_time:
                return False
            merged_data = safe_data
        updated_at = max(updated_at, previous_time)
        if previous_data == merged_data and number(existing.get("updated_at")) == updated_at:
            return False
    else:
        merged_data = safe_data
    cache[name] = {"data": merged_data, "updated_at": updated_at}
    return True


def collect_nested_cache(
    cache: dict[str, dict[str, Any]], items: Any, updated_at: float, depth: int = 0
) -> set[str]:
    """Upsert cache entries and recursively expand Travian Collection:* payloads."""
    changed: set[str] = set()
    if depth > 10:
        return changed
    if isinstance(items, dict):
        if isinstance(items.get("name"), str):
            items = [items]
        else:
            items = list(items.values())
    if not isinstance(items, list):
        return changed
    for item in items:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        data = item.get("data", {})
        if isinstance(name, str) and name.strip():
            if upsert_cache_entity(cache, name, data, updated_at):
                changed.add(name)
        if isinstance(data, dict) and "cache" in data:
            changed.update(collect_nested_cache(cache, data["cache"], updated_at, depth + 1))
    return changed


class SQLiteStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.cache: dict[str, dict[str, Any]] = {}
        self.last_packet: float | None = None
        self.history_buckets: set[tuple[str, int]] = set()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS cache_entities ("
                "name TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at REAL NOT NULL, "
                "params TEXT NOT NULL DEFAULT '{}')"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS entity_history ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, "
                "observed_at REAL NOT NULL, data TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_entity_history_name_time "
                "ON entity_history(name, observed_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_entity_history_time "
                "ON entity_history(observed_at)"
            )
            cache_columns = {row[1] for row in connection.execute("PRAGMA table_info(cache_entities)")}
            if "params" not in cache_columns:
                connection.execute("ALTER TABLE cache_entities ADD COLUMN params TEXT NOT NULL DEFAULT '{}'")
            for history_name, observed_at in connection.execute(
                "SELECT name, MAX(observed_at) FROM entity_history "
                "WHERE name LIKE 'Village:%' GROUP BY name"
            ):
                self.history_buckets.add((history_name, int(float(observed_at) // 60)))
            rows = connection.execute(
                "SELECT name, data, updated_at, params FROM cache_entities"
            ).fetchall()
            for name, raw_data, updated_at, raw_params in rows:
                try:
                    self.cache[name] = {
                        "data": json.loads(raw_data), "updated_at": float(updated_at),
                        "params": json.loads(raw_params or "{}"),
                    }
                except (json.JSONDecodeError, TypeError, ValueError):
                    continue
            migrated: set[str] = set()
            for entity in list(self.cache.values()):
                data = entity.get("data")
                if isinstance(data, dict) and "cache" in data:
                    migrated.update(collect_nested_cache(
                        self.cache, data["cache"], number(entity.get("updated_at"))
                    ))
            if migrated:
                connection.executemany(
                    "INSERT INTO cache_entities(name, data, updated_at, params) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at, params=excluded.params",
                    [
                        (
                            name,
                            json.dumps(self.cache[name]["data"], ensure_ascii=False, allow_nan=False),
                            self.cache[name]["updated_at"],
                            json.dumps(self.cache[name].get("params", {}), ensure_ascii=False, allow_nan=False),
                        )
                        for name in migrated
                    ],
                )
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = 'last_packet'"
            ).fetchone()
            if row:
                self.last_packet = timestamp(row[0])
            if self.last_packet is None and self.cache:
                self.last_packet = max(item["updated_at"] for item in self.cache.values())

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=15.0)
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def ingest(self, packet: IngestPacket) -> int:
        cache = packet.payload.get("cache", [])
        with self.lock:
            working_cache = copy.deepcopy(self.cache)
            changed = collect_nested_cache(working_cache, cache, float(packet.timestamp))
            response = packet.payload.get("response")
            if response:
                path = urlsplit(packet.url).path.strip("/") or "unknown"
                response_name = f"Response:{path}"
                params = as_dict(packet.payload.get("params"))
                for param_name in ("villageId", "locationId"):
                    param_value = normalized_key(params.get(param_name, ""))
                    if param_value:
                        response_name += f":{normalized_key(param_name)}-{param_value}"
                controller = normalized_key(packet.payload.get("controller", ""))
                action = normalized_key(packet.payload.get("action", ""))
                if controller or action:
                    response_name += f":{controller or 'unknown'}:{action or 'unknown'}"
                working_cache[response_name] = {
                    "data": json_safe(response),
                    "updated_at": float(packet.timestamp),
                    "params": json_safe(packet.payload.get("params", {})),
                }
                changed.add(response_name)
            game_rules = packet.payload.get("game_rules")
            if isinstance(game_rules, dict):
                working_cache["Rules:client"] = {
                    "data": json_safe(game_rules),
                    "updated_at": float(packet.timestamp),
                }
                changed.add("Rules:client")
            updates = {name: working_cache[name] for name in changed}
            with self.connection() as connection:
                connection.executemany(
                    "INSERT INTO cache_entities(name, data, updated_at, params) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at, params=excluded.params",
                    [
                        (
                            name, json.dumps(item["data"], ensure_ascii=False, allow_nan=False), item["updated_at"],
                            json.dumps(item.get("params", {}), ensure_ascii=False, allow_nan=False),
                        )
                        for name, item in updates.items()
                    ],
                )
                history_rows: list[tuple[str, float, str]] = []
                minute_bucket = int(packet.timestamp // 60)
                for name, item in updates.items():
                    relevant = name.startswith((
                        "Village:", "Building:", "BuildingQueue:", "UnitQueue:",
                        "CelebrationQueue:", "Research:",
                    ))
                    if not relevant:
                        continue
                    if name.startswith("Village:"):
                        bucket_key = (name, minute_bucket)
                        if bucket_key in self.history_buckets:
                            continue
                        self.history_buckets.add(bucket_key)
                    history_rows.append((
                        name, float(packet.timestamp),
                        json.dumps(item["data"], ensure_ascii=False, allow_nan=False),
                    ))
                if history_rows:
                    connection.executemany(
                        "INSERT INTO entity_history(name, observed_at, data) VALUES (?, ?, ?)",
                        history_rows,
                    )
                connection.execute("DELETE FROM entity_history WHERE observed_at < ?", (float(packet.timestamp) - 172800,))
                self.history_buckets = {
                    (name, bucket) for name, bucket in self.history_buckets
                    if bucket >= minute_bucket - 2880
                }
                connection.execute(
                    "INSERT INTO metadata(key, value) VALUES ('last_packet', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(packet.timestamp),),
                )
            self.cache = working_cache
            self.last_packet = float(packet.timestamp)
        return len(updates)

    def replace(self, entities: dict[str, dict[str, Any]], packet_time: float) -> None:
        safe_entities = {
            name: {"data": json_safe(item["data"]), "updated_at": float(item["updated_at"])}
            for name, item in entities.items()
        }
        with self.lock:
            with self.connection() as connection:
                connection.execute("DELETE FROM cache_entities")
                connection.execute("DELETE FROM entity_history")
                connection.executemany(
                    "INSERT INTO cache_entities(name, data, updated_at, params) VALUES (?, ?, ?, ?)",
                    [
                        (
                            name, json.dumps(item["data"], ensure_ascii=False, allow_nan=False), item["updated_at"],
                            json.dumps(item.get("params", {}), ensure_ascii=False, allow_nan=False),
                        )
                        for name, item in safe_entities.items()
                    ],
                )
                connection.execute(
                    "INSERT INTO metadata(key, value) VALUES ('last_packet', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(packet_time),),
                )
            self.cache = safe_entities
            self.history_buckets.clear()
            self.last_packet = packet_time

    def reset(self) -> None:
        with self.lock:
            with self.connection() as connection:
                connection.execute("DELETE FROM cache_entities")
                connection.execute("DELETE FROM entity_history")
                connection.execute("DELETE FROM metadata")
            self.cache.clear()
            self.history_buckets.clear()
            self.last_packet = None

    def snapshot(self) -> tuple[dict[str, dict[str, Any]], float | None]:
        with self.lock:
            return copy.deepcopy(self.cache), self.last_packet


STORE = SQLiteStore(DB_PATH)


class WebSocketManager:
    def __init__(self) -> None:
        self.clients: dict[WebSocket, asyncio.Queue[str]] = {}
        self.tasks: dict[WebSocket, asyncio.Task[None]] = {}

    async def connect(self, websocket: WebSocket, state: dict[str, Any]) -> None:
        await websocket.accept()
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=3)
        self.clients[websocket] = queue
        queue.put_nowait(json.dumps(state, ensure_ascii=False, allow_nan=False))
        self.tasks[websocket] = asyncio.create_task(self.sender(websocket, queue))

    async def sender(self, websocket: WebSocket, queue: asyncio.Queue[str]) -> None:
        try:
            while True:
                await websocket.send_text(await queue.get())
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self.clients.pop(websocket, None)
            self.tasks.pop(websocket, None)

    async def disconnect(self, websocket: WebSocket) -> None:
        self.clients.pop(websocket, None)
        task = self.tasks.pop(websocket, None)
        if task and task is not asyncio.current_task():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    def broadcast(self, state: dict[str, Any]) -> None:
        message = json.dumps(state, ensure_ascii=False, allow_nan=False)
        for websocket, queue in list(self.clients.items()):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(message)

    async def close(self) -> None:
        for websocket in list(self.clients):
            with suppress(RuntimeError, ConnectionError):
                await websocket.close(code=1001)
            await self.disconnect(websocket)


MANAGER = WebSocketManager()


TROOP_CATEGORIES = ("home", "reinforcements", "present", "moving", "elsewhere")
TROOP_SOURCE_CATEGORIES = {
    "stationary": ("home", "reinforcements", "present"),
    "moving": ("moving",),
    "elsewhere": ("elsewhere",),
}


def empty_troop_counts() -> dict[str, int | None]:
    return {category: 0 for category in TROOP_CATEGORIES}


def empty_troop_summary() -> dict[str, Any]:
    return {
        "status": "missing_data",
        "sources": {
            kind: {"complete": False, "updated_at": None}
            for kind in TROOP_SOURCE_CATEGORIES
        },
        **empty_troop_counts(),
        "units": [],
    }


def troop_units(value: Any) -> dict[str, int] | None:
    """Parse local unit IDs without turning malformed or masked data into zeroes."""
    if isinstance(value, list):
        value = {str(index): count for index, count in enumerate(value, 1)}
    if not isinstance(value, dict):
        return None
    result: dict[str, int] = {}
    for unit_id, raw_count in value.items():
        count = optional_number(raw_count)
        if count is None or count < 0 or not count.is_integer():
            return None
        if count:
            result[str(unit_id)] = int(count)
    return result


def reconcile_village_troop_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], set[str]]:
    """Use the newest location for copies of one troop within a single village."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        grouped.setdefault(record["troop_id"], []).append(record)
    resolved: list[dict[str, Any]] = []
    unknown_sources: set[str] = set()
    for group in grouped.values():
        if len({record["category"] for record in group}) == 1:
            resolved.extend(group)
            continue
        latest = max(number(record.get("updated_at")) for record in group)
        newest = [record for record in group if number(record.get("updated_at")) == latest]
        resolved.extend(newest)
        categories = {record["category"] for record in newest}
        if len(categories) > 1:
            for kind, kind_categories in TROOP_SOURCE_CATEGORIES.items():
                if categories.intersection(kind_categories):
                    unknown_sources.add(kind)
    return resolved, unknown_sources


def village_troop_details(
    cache: dict[str, dict[str, Any]], village_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, dict[str, Any]], set[str]]:
    records: list[dict[str, Any]] = []
    sources: dict[str, dict[str, Any]] = {}
    unknown_sources: set[str] = set()
    for kind in TROOP_SOURCE_CATEGORIES:
        collection_name = f"Collection:Troops:{kind}:{village_id}"
        entity = cache.get(collection_name, {})
        data = as_dict(entity.get("data"))
        complete = integer(data.get("operation")) == 1
        sources[kind] = {
            "complete": complete,
            "updated_at": number(entity.get("updated_at")) or None,
        }
        if not complete:
            continue
        entries = data.get("cache")
        if not isinstance(entries, list):
            unknown_sources.add(kind)
            continue
        for index, entry in enumerate(entries):
            troop = as_dict(entry.get("data")) if isinstance(entry, dict) else {}
            if not troop:
                unknown_sources.add(kind)
                continue
            origin_id = pick(troop, "villageId", "villageID", "village_id", default=None)
            origin_id = str(origin_id) if origin_id not in (None, "") else None
            if kind != "stationary" and origin_id is None:
                unknown_sources.add(kind)
                continue
            if kind != "stationary" and origin_id != village_id:
                continue
            if kind == "stationary":
                if origin_id is None:
                    unknown_sources.add(kind)
                    continue
                category = "home" if origin_id == village_id else "reinforcements"
            else:
                category = kind
            tribe_id = pick(troop, "tribeId", "tribe_id", "tribe", default=None)
            # Nature reinforcements are intentionally excluded from both cards and totals.
            if category == "reinforcements" and str(tribe_id) == "4":
                continue
            masked = normalized_key(pick(troop, "filter", default="")) == "mask"
            masked = masked or normalized_key(pick(troop, "isMasked", default="")) in {"1", "true", "yes"}
            if masked:
                unknown_sources.add(kind)
                continue
            units = troop_units(pick(troop, "units", "troops", default=None))
            if units is None:
                unknown_sources.add(kind)
                continue
            troop_id = pick(troop, "troopId", "id", default=None)
            if troop_id in (None, "") and isinstance(entry, dict):
                entity_name = str(pick(entry, "name", default=""))
                troop_id = entity_name.partition(":")[2] if entity_name.startswith("Troops:") else entity_name
            if troop_id in (None, ""):
                troop_id = f"{collection_name}:{index}"
            records.append({
                "troop_id": str(troop_id),
                "tribe_id": "" if tribe_id in (None, "") else str(tribe_id),
                "category": category,
                "units": units,
                "updated_at": number(entity.get("updated_at")),
            })
    records, reconciled_unknown_sources = reconcile_village_troop_records(records)
    unknown_sources.update(reconciled_unknown_sources)
    summary = summarize_troop_records(records, sources, unknown_sources)
    return summary, records, sources, unknown_sources


def summarize_troop_records(
    records: list[dict[str, Any]],
    sources: dict[str, dict[str, Any]],
    unknown_sources: set[str],
) -> dict[str, Any]:
    """Aggregate unique troop entities; account moving troops can occur in two villages."""
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for record in records:
        key = (record["category"], record["troop_id"])
        previous = unique.get(key)
        if previous is None or number(record.get("updated_at")) >= number(previous.get("updated_at")):
            unique[key] = record
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for record in unique.values():
        category = record["category"]
        for unit_id, count in record["units"].items():
            key = (record["tribe_id"], unit_id)
            row = rows.setdefault(key, {
                "tribe_id": record["tribe_id"] or None,
                "unit_id": unit_id,
                **empty_troop_counts(),
            })
            row[category] += count
    known = {
        category: all(
            sources.get(kind, {}).get("complete", False) and kind not in unknown_sources
            for kind, categories in TROOP_SOURCE_CATEGORIES.items() if category in categories
        )
        for category in TROOP_CATEGORIES
    }
    totals = empty_troop_counts()
    for row in rows.values():
        row["present"] = row["home"] + row["reinforcements"]
        for category in TROOP_CATEGORIES:
            if not known[category]:
                row[category] = None
            elif category != "present":
                totals[category] += row[category]
    totals["present"] = totals["home"] + totals["reinforcements"]
    for category in TROOP_CATEGORIES:
        if not known[category]:
            totals[category] = None
    complete_count = sum(bool(source.get("complete")) for source in sources.values())
    status = (
        "calculated" if complete_count == len(TROOP_SOURCE_CATEGORIES) and not unknown_sources
        else "missing_data" if complete_count == 0
        else "partial"
    )
    units = sorted(rows.values(), key=lambda row: (
        integer(row["unit_id"], 10**9), integer(row["tribe_id"], 10**9),
        str(row["tribe_id"] or ""), str(row["unit_id"]),
    ))
    return {
        "status": status,
        "sources": copy.deepcopy(sources),
        **totals,
        "units": units,
    }


def village_troop_summary(cache: dict[str, dict[str, Any]], village_id: str) -> dict[str, Any]:
    return village_troop_details(cache, village_id)[0]


def empty_village(village_id: str) -> dict[str, Any]:
    return {
        "id": village_id,
        "name": f"Vesnice {village_id}",
        "x": None,
        "y": None,
        "population": 0,
        "tribe_id": None,
        "troop_summary": empty_troop_summary(),
        "resources": {
            key: {"amount": 0.0, "production": 0.0, "capacity": 0.0, "updated_at": time.time()}
            for key in RESOURCE_KEYS
        },
        "merchants": {"free": 0, "total": 0, "busy": 0},
        "buildings": [],
        "queue": [],
        "movements": [],
    }


def own_collection_village_ids(cache: dict[str, dict[str, Any]]) -> set[str]:
    collection = cache.get("Collection:Village:own")
    if not collection or integer(as_dict(collection.get("data")).get("operation", 1), 1) != 1:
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
            name = item.get("name", "")
            if isinstance(name, str) and name.startswith("Village:"):
                result.add(name.partition(":")[2])
            data = item.get("data")
            if isinstance(data, dict):
                visit(data.get("cache"), depth + 1)

    visit(as_dict(collection.get("data")).get("cache"))
    return result


def discover_villages(cache: dict[str, dict[str, Any]]) -> set[str]:
    village_ids: set[str] = set()
    for name, entity in cache.items():
        entity_type, separator, entity_id = name.partition(":")
        data = entity.get("data")
        if separator and entity_type in VILLAGE_SCOPED_ENTITIES and entity_id:
            village_ids.add(entity_id)
        if entity_type in {"Building", "Movement"}:
            reference = village_reference(data)
            if reference:
                village_ids.add(reference)
    own_ids = own_collection_village_ids(cache)
    if own_ids:
        village_ids.intersection_update(own_ids)
    return village_ids


def parse_building_records(container: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if isinstance(container, list):
        for item in container:
            if isinstance(item, dict):
                records.append(item)
        return records
    if not isinstance(container, dict):
        return records
    if pick(container, "buildingType", "building_type", "gid", default=None) is not None:
        return [container]
    for key, value in container.items():
        if isinstance(value, dict):
            record = dict(value)
            if normalized_key(key).isdigit():
                record.setdefault("slot", integer(key))
            records.append(record)
        elif isinstance(value, list):
            records.extend(parse_building_records(value))
    return records


def village_buildings(cache: dict[str, dict[str, Any]], village_id: str) -> list[dict[str, Any]]:
    candidates: list[tuple[float, dict[str, Any]]] = []
    collection = cache.get(f"BuildingCollection:{village_id}")
    if collection:
        data = collection.get("data")
        container = find_value(data, ("buildings", "buildingCollection", "buildingList", "slots"), 2)
        for record in parse_building_records(container if container is not None else data):
            candidates.append((number(collection.get("updated_at")), record))
    for name, entity in cache.items():
        if name.startswith("Building:") and village_reference(entity.get("data")) == village_id:
            candidates.append((number(entity.get("updated_at")), as_dict(entity.get("data"))))
    by_slot: dict[int, tuple[float, dict[str, Any]]] = {}
    for updated_at, record in candidates:
        slot = integer(pick(record, "slot", "locationId", "location", "position", "spot", default=0))
        if not 1 <= slot <= 40:
            possible_id = integer(pick(record, "id", default=0))
            if 1 <= possible_id <= 40:
                slot = possible_id
        if not 1 <= slot <= 40:
            continue
        building_type = integer(pick(record, "buildingType", "building_type", "gid", "buildingId", "type", default=0))
        level = integer(pick(record, "level", "lvl", "currentLevel", default=0))
        previous = by_slot.get(slot)
        if previous and previous[0] >= updated_at:
            continue
        by_slot[slot] = (updated_at, {
            "slot": slot,
            "building_type": building_type,
            "name": building_name(building_type),
            "level": max(0, level),
        })
    return [copy.deepcopy(item[1]) for item in sorted(by_slot.values(), key=lambda item: item[1]["slot"])]


def walk_dicts(value: Any, depth: int = 0) -> Iterable[dict[str, Any]]:
    if depth > 6:
        return
    if isinstance(value, dict):
        yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from walk_dicts(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, (dict, list)):
                yield from walk_dicts(child, depth + 1)


def village_queue(
    cache: dict[str, dict[str, Any]], village_id: str, buildings: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    now = time.time()
    entity = cache.get(f"BuildingQueue:{village_id}")
    if not entity:
        return []
    data = as_dict(entity.get("data"))
    records: list[tuple[int, int, dict[str, Any]]] = []
    raw_queues = data.get("queues")
    if isinstance(raw_queues, dict):
        for raw_type, queue_records in raw_queues.items():
            if not isinstance(queue_records, list):
                continue
            for position, record in enumerate(queue_records):
                if isinstance(record, dict):
                    records.append((integer(record.get("queueType", raw_type)) or 0, position, record))
    else:
        for position, record in enumerate(walk_dicts(data)):
            records.append((integer(record.get("queueType", 0)) or 0, position, record))
    building_by_slot = {item["slot"]: item for item in buildings}
    rules = as_dict(cache.get("Rules:client", {}).get("data"))
    can_finish_rules = as_dict(rules.get("can_finish_instantly"))
    time_free = number(rules.get("time_free")) or 300
    village_type = integer(as_dict(cache.get(f"Village:{village_id}", {}).get("data")).get("type"))
    fresh = number(entity.get("updated_at")) is not None and now - number(entity.get("updated_at")) <= 900
    queue: list[dict[str, Any]] = []
    queued_counts: dict[int, int] = {}
    seen: set[tuple[Any, ...]] = set()
    for queue_type, queue_position, record in records:
        if queue_type == 5:
            continue
        has_time = pick(record, "finishTime", "timeEnd", "endTime", "finished", "completionTime", default=None) is not None
        has_build = pick(record, "buildingType", "building_type", "gid", "targetLevel", "toLevel", default=None) is not None
        has_slot = pick(record, "slot", "locationId", "location", "position", default=None) is not None
        if not ((has_time and (has_build or has_slot)) or (has_build and has_slot)):
            continue
        slot = integer(pick(record, "slot", "locationId", "location", "position", "spot", default=0))
        existing = building_by_slot.get(slot, {})
        building_type = integer(pick(
            record, "buildingType", "building_type", "gid", "buildingId", "type",
            default=existing.get("building_type", 0),
        ))
        queued_counts[slot] = queued_counts.get(slot, 0) + 1
        explicit_current = pick(record, "currentLevel", "fromLevel", default=None)
        legacy_level = pick(record, "level", "lvl", default=None)
        target_level = integer(pick(
            record, "targetLevel", "toLevel", "nextLevel", "levelTarget",
            default=legacy_level if legacy_level is not None else integer(existing.get("level", 0)) + queued_counts[slot],
        ))
        level = integer(explicit_current, integer(existing.get("level", target_level - 1), target_level - 1))
        finish_time = timestamp(pick(record, "finishTime", "timeEnd", "endTime", "finished", "completionTime", default=None))
        start_time = timestamp(pick(record, "timeStart", "startTime", "started", "beginTime", default=None))
        master_builder = queue_type == 4
        master_waiting = master_builder and (start_time is None or start_time <= 0)
        waiting = master_waiting or normalized_key(pick(record, "waiting", default="")) in {"1", "true", "yes"}
        if not waiting and finish_time is not None and finish_time <= now:
            continue
        can_finish = can_finish_rules.get(str(building_type)) is True
        free_eligible = (
            queue_type in {1, 2} and queue_position == 0 and not waiting
            and start_time is not None and 0 < start_time <= now
            and can_finish and fresh and village_type is not None and village_type not in {4, 7}
        )
        free_finish = free_eligible and finish_time is not None and now < finish_time <= now + time_free
        identity = (slot, building_type, target_level, finish_time, queue_type, queue_position)
        if identity in seen:
            continue
        seen.add(identity)
        queue.append({
            "slot": slot,
            "building_type": building_type,
            "name": building_name(building_type),
            "level": max(0, level),
            "target_level": max(0, target_level),
            "start_time": start_time,
            "finish_time": None if waiting else finish_time,
            "queue_type": queue_type,
            "queue_position": queue_position,
            "master_builder": master_builder,
            "waiting": waiting,
            "free_finish_eligible": free_eligible,
            "free_finish": free_finish,
            "time_free": time_free,
        })
    queue.sort(key=lambda item: (item["waiting"], item["finish_time"] is None, item["finish_time"] or 0, item["slot"]))
    return queue


def merchants(cache: dict[str, dict[str, Any]], village_id: str) -> dict[str, int]:
    entity = cache.get(f"Merchants:{village_id}")
    data = entity.get("data") if entity else {}
    free_value = optional_number(find_value(data, ("merchantsFree", "freeMerchants", "availableMerchants", "free", "available"), 2))
    total_value = optional_number(find_value(data, ("maxMerchants", "totalMerchants", "merchantsTotal", "merchantsMax", "merchantCapacity", "max", "total", "maximum"), 2))
    busy_value = optional_number(find_value(data, ("merchantsBusy", "busyMerchants", "usedMerchants", "busy", "used"), 2))
    if busy_value is None:
        in_offers = optional_number(pick(data, "inOffers", "offers", default=None))
        in_transport = optional_number(pick(data, "inTransport", "transport", default=None))
        if in_offers is not None or in_transport is not None:
            busy_value = number(in_offers) + number(in_transport)
    free = max(0, integer(free_value))
    total = max(0, integer(total_value))
    busy = max(0, integer(busy_value))
    if free_value is None:
        free = max(0, total - busy)
    if busy_value is None:
        busy = max(0, total - free)
    total = max(total, free + busy)
    return {"free": free, "total": total, "busy": busy}


def village_movements(
    cache: dict[str, dict[str, Any]], village_id: str, village_names: dict[str, str], now: float,
) -> list[dict[str, Any]]:
    result: dict[tuple[str, str], tuple[int, dict[str, Any]]] = {}
    for name, entity in cache.items():
        entity_type = name.partition(":")[0]
        if entity_type not in {"Movement", "Troops", "TroopsMovementInfo"}:
            continue
        original = as_dict(entity.get("data"))
        data = original
        if entity_type == "Troops":
            movement = as_dict(original.get("movement"))
            if not movement:
                continue
            data = {**original, **movement}

        origin_id = movement_endpoint(data, True)
        destination_id = movement_endpoint(data, False)
        own_reference = village_reference(original)
        explicit_direction = normalized_key(pick(data, "direction", "movementDirection", default=""))
        incoming_hint = normalized_key(pick(data, "isIncoming", "incoming", default=""))
        if destination_id == village_id and origin_id == village_id:
            direction = "internal"
        elif destination_id == village_id:
            direction = "incoming"
        elif origin_id == village_id:
            direction = "outgoing"
        elif own_reference == village_id:
            if "in" in explicit_direction or "prich" in explicit_direction or incoming_hint in {"1", "true", "yes"}:
                direction = "incoming"
            elif "out" in explicit_direction or "odch" in explicit_direction or incoming_hint in {"0", "false", "no"}:
                direction = "outgoing"
            else:
                continue
        else:
            continue

        origin_fallback = pick(original, "villageNameStart", "startVillageName", default=None)
        destination_fallback = pick(original, "villageNameTarget", "targetVillageName", "villageNameLocation", default=None)
        if str(pick(original, "villageId", default="")) == str(origin_id):
            origin_fallback = pick(original, "villageName", default=origin_fallback)
        if str(pick(original, "villageId", default="")) == str(destination_id):
            destination_fallback = pick(original, "villageName", default=destination_fallback)
        origin = village_names.get(origin_id or "", str(origin_fallback or (f"Vesnice {origin_id}" if origin_id and origin_id != "0" else "Neznámý původ")))
        destination = village_names.get(destination_id or "", str(destination_fallback or (f"Vesnice {destination_id}" if destination_id and destination_id != "0" else "Neznámý cíl")))
        resources = best_resources(data, ("resources", "transportedResources", "shipmentResources", "res"))
        arrival = timestamp(pick(data, "arrivalTime", "timeEnd", "finishTime", "timeFinish", "endTime", "arrival", default=None))
        if arrival is not None and arrival <= now:
            continue
        troops = pick(original, "troops", "units", "army", default={})
        kind = movement_kind(pick(data, "movementType", "type", "kind", "category", default="other"))
        if kind not in {"attack", "raid", "reinforcement", "trade", "return", "adventure", "settle"}:
            attack_hint = normalized_key(pick(data, "attackType", "isAttack", "isRaid", default=""))
            if "raid" in attack_hint or normalized_key(pick(data, "isRaid", default="")) == "true":
                kind = "raid"
            elif attack_hint not in {"", "0", "false", "none"}:
                kind = "attack"
            elif any(value > 0 for value in resources.values()):
                # Numeric movement type codes (for example 7, 12, 33 or 50) are
                # merchant transports whenever the movement carries resources.
                kind = "trade"
        movement_id = str(pick(data, "troopId", "id", default=name.partition(":")[2]))
        score = (2 if troops else 0) + (1 if any(resources.values()) else 0)
        result_key = (village_id, movement_id)
        previous = result.get(result_key)
        if previous and previous[0] > score:
            continue
        result[result_key] = (score, {
            "id": movement_id,
            "type": kind,
            "direction": direction,
            "village_id": village_id,
            "origin": origin,
            "destination": destination,
            "arrival_time": arrival,
            "resources": resources,
            "troops": json_safe(troops),
            "tribe_id": pick(original, "tribeId", "tribe_id", "tribe", default=None),
        })
    movements = [item[1] for item in result.values()]
    movements.sort(key=lambda item: (item["arrival_time"] is None, item["arrival_time"] or 0, item["id"]))
    return movements


def build_state(
    now: float | None = None,
    cache: dict[str, dict[str, Any]] | None = None,
    last_packet: float | None = None,
) -> dict[str, Any]:
    if now is None:
        now = time.time()
    if cache is None:
        cache, last_packet = STORE.snapshot()
    village_ids = discover_villages(cache)
    names: dict[str, str] = {}
    for village_id in village_ids:
        entity = cache.get(f"Village:{village_id}", {})
        data = as_dict(entity.get("data"))
        name = pick(data, "name", "villageName", "title", default=None)
        names[village_id] = str(name) if name not in (None, "") else f"Vesnice {village_id}"
    villages: list[dict[str, Any]] = []
    account_troop_records: list[dict[str, Any]] = []
    account_troop_sources = {
        kind: {"complete": bool(village_ids), "updated_at": None}
        for kind in TROOP_SOURCE_CATEGORIES
    }
    account_unknown_troop_sources: set[str] = set()
    for village_id in village_ids:
        entity = cache.get(f"Village:{village_id}", {})
        data = as_dict(entity.get("data"))
        resource_entity = cache.get(f"Resources:{village_id}") or cache.get(f"Storage:{village_id}") or entity
        resource_data = resource_entity.get("data", {})
        updated_at = number(resource_entity.get("updated_at"), number(entity.get("updated_at"), time.time()))
        amounts = best_resources(resource_data, ("resources", "storage", "stock", "currentResources", "amounts"))
        if resource_data is not data and not any(amounts.values()):
            amounts = best_resources(data, ("resources", "storage", "stock", "currentResources", "amounts"))
        production = best_resources(resource_data, ("production", "productionPerHour", "resourceProduction", "hourlyProduction", "income"))
        if resource_data is not data and not any(production.values()):
            production = best_resources(data, ("production", "productionPerHour", "resourceProduction", "hourlyProduction", "income"))
        limits = capacities(resource_data)
        if resource_data is not data and not any(limits.values()):
            limits = capacities(data)
        coordinates = as_dict(pick(data, "coordinates", "coordinate", "position", default={}))
        x = pick(data, "x", default=pick(coordinates, "x", default=None))
        y = pick(data, "y", default=pick(coordinates, "y", default=None))
        buildings = village_buildings(cache, village_id)
        troop_summary, troop_records, troop_sources, unknown_troop_sources = village_troop_details(cache, village_id)
        account_troop_records.extend(troop_records)
        account_unknown_troop_sources.update(unknown_troop_sources)
        for kind, source in troop_sources.items():
            account_troop_sources[kind]["complete"] = account_troop_sources[kind]["complete"] and source["complete"]
            updated = number(source.get("updated_at"))
            account_troop_sources[kind]["updated_at"] = max(number(account_troop_sources[kind]["updated_at"]), updated) or None
        village = empty_village(village_id)
        village.update({
            "name": names[village_id],
            "x": x,
            "y": y,
            "population": max(0, integer(pick(data, "population", "pop", "inhabitants", default=0))),
            "tribe_id": pick(data, "tribeId", "tribe_id", "tribe", default=None),
            "troop_summary": troop_summary,
            "resources": {
                key: {
                    "amount": max(0.0, amounts[key]),
                    "production": production[key],
                    "capacity": limits[key],
                    "updated_at": updated_at,
                }
                for key in RESOURCE_KEYS
            },
            "merchants": merchants(cache, village_id),
            "buildings": buildings,
            "queue": village_queue(cache, village_id, buildings),
            "movements": village_movements(cache, village_id, names, now),
        })
        villages.append(village)
    villages.sort(key=lambda item: (item["name"].casefold(), integer(item["id"])))
    raw_entities = [
        {"name": name, "data": item["data"], "updated_at": item["updated_at"], "params": item.get("params", {})}
        for name, item in sorted(cache.items(), key=lambda pair: pair[0].casefold())
    ]
    total_production = {
        key: sum(village["resources"][key]["production"] for village in villages)
        for key in RESOURCE_KEYS
    }
    try:
        optimizer = optimizer_from_state(cache, now)
        optimizer["transports"] = build_transports(cache, now, optimizer)
        optimizer["data_updated_at"] = last_packet
        optimizer["stale"] = bool(optimizer.get("stale")) or last_packet is None
        optimizer["network_stale"] = last_packet is None or now - last_packet > 900
    except Exception as exc:  # A recommendation failure must not break the passive dashboard.
        optimizer = {
            "version": 1, "generated_at": now, "status": "error",
            "recommendations": [], "blocked": [], "expansion": [],
            "issues": [f"Výpočet byl zastaven: {type(exc).__name__}: {exc}"],
            "limitations": [], "candidate_count": 0,
            "data_updated_at": last_packet, "stale": True,
        }
    account_troop_summary = summarize_troop_records(
        account_troop_records, account_troop_sources, account_unknown_troop_sources,
    )
    return {
        "server_time": now,
        "last_packet": last_packet,
        "villages": villages,
        "raw_entities": raw_entities,
        "optimizer": optimizer,
        "stats": {
            "total_production": total_production,
            "merchants_free": sum(village["merchants"]["free"] for village in villages),
            "merchants_total": sum(village["merchants"]["total"] for village in villages),
            "troop_summary": account_troop_summary,
        },
    }


def mock_entities() -> dict[str, dict[str, Any]]:
    now = time.time()
    entities: dict[str, dict[str, Any]] = {}

    def add(name: str, data: Any) -> None:
        entities[name] = {"data": data, "updated_at": now}

    village_specs = [
        ("536887296", "Hlavní vesnice", 12, -8, 684,
         [9050, 5200, 4100, 6300], [1500, 1080, 900, 720], [10000, 10000, 10000, 12000], 4, 8),
        ("536887297", "Pole u lesa", 18, -3, 412,
         [2200, 2800, 1600, 10900], [840, 900, 660, 1080], [8000, 8000, 8000, 12000], 2, 5),
        ("536887298", "Železný důl", 7, 4, 537,
         [4300, 3900, 6100, 2800], [720, 780, 1440, -120], [9000, 9000, 9000, 9000], 1, 6),
    ]
    for village_id, name, x, y, population, amounts, production, limits, free, total in village_specs:
        add(f"Village:{village_id}", {
            "name": name, "coordinates": {"x": x, "y": y}, "population": population,
            "resources": amounts, "production": {str(index): value for index, value in enumerate(production, 1)},
            "storageCapacity": {"warehouse": limits[0], "granary": limits[3]},
        })
        add(f"Merchants:{village_id}", {"merchantsFree": free, "maxMerchants": total})
        field_types = [1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 4, 4]
        buildings = [
            {"slot": slot, "buildingType": building_type, "level": 3 + ((slot + int(village_id[-1])) % 5)}
            for slot, building_type in enumerate(field_types, 1)
        ]
        inner_types = {19: 15, 20: 16, 21: 17, 22: 10, 23: 11, 24: 19, 25: 20, 26: 22, 28: 23, 30: 25, 33: 33}
        buildings.extend(
            {"slot": slot, "buildingType": building_type, "level": 2 + (slot % 4)}
            for slot, building_type in inner_types.items()
        )
        add(f"BuildingCollection:{village_id}", {"villageId": village_id, "buildings": buildings})
    add("BuildingQueue:536887296", {"villageId": "536887296", "queue": [
        {"slot": 19, "buildingType": 15, "currentLevel": 5, "targetLevel": 6,
         "timeStart": now - 420, "finishTime": now + 1380}
    ]})
    add("BuildingQueue:536887297", {"villageId": "536887297", "queue": []})
    add("BuildingQueue:536887298", {"villageId": "536887298", "queue": [
        {"slot": 9, "buildingType": 3, "currentLevel": 6, "targetLevel": 7,
         "timeStart": now - 300, "finishTime": now + 840},
        {"slot": 24, "buildingType": 19, "currentLevel": 4, "targetLevel": 5,
         "timeStart": now - 100, "finishTime": now + 2160},
    ]})
    add("Movement:91001", {
        "movementType": "trade", "sourceVillageId": "536887296", "targetVillageId": "536887297",
        "timeEnd": now + 620, "resources": [800, 500, 200, 0],
    })
    add("Movement:91002", {
        "movementType": "trade", "sourceVillageId": "536887298", "targetVillageId": "536887296",
        "timeEnd": now + 1080, "resources": {"1": 0, "2": 300, "3": 900, "4": 400},
    })
    add("Movement:91003", {
        "movementType": "attack", "sourceVillageId": "999999999", "targetVillageId": "536887297",
        "timeEnd": now + 940, "troops": {"1": 120, "2": 80, "3": 12},
    })
    add("Movement:91004", {
        "movementType": "reinforcement", "sourceVillageId": "536887298", "targetVillageId": "536887296",
        "timeEnd": now + 1480, "troops": {"1": 60, "4": 25},
    })
    add("Movement:91005", {
        "movementType": "raid", "sourceVillageId": "536887297", "targetVillageId": "888888888",
        "timeEnd": now + 460, "troops": {"1": 45, "5": 10},
    })
    add("Player:12001", {"name": "Ukázkový hráč", "villages": [
        {"id": "536887296"}, {"id": "536887297"}, {"id": "536887298"},
    ]})
    add("Response:api/v1/player", {"status": "ok", "villages": 3})
    return entities


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await MANAGER.close()


app = FastAPI(title="Travian Kingdoms – lokální přehled", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
async def index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(status_code=503, detail="Soubor static/index.html chybí.")
    return FileResponse(index_path)


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    return {
        "app": "tk-dashboard",
        "version": APP_VERSION,
        "pid": os.getpid(),
        "night_plan": True,
        "instance": os.environ.get("TK_DESKTOP_INSTANCE", ""),
        "frozen": bool(getattr(sys, "frozen", False)),
        "server_time": time.time(),
    }


@app.get("/api/state")
async def api_state() -> dict[str, Any]:
    return build_state()


@app.get("/api/night-plan")
async def api_night_plan(wake: str | None = None, wake_ts: float | None = None) -> dict[str, Any]:
    now = time.time()
    if wake_ts is not None:
        wake_time = float(wake_ts)
        if wake_time <= now + 30.0:
            raise HTTPException(status_code=400, detail="Čas probuzení už proběhl. Zadej nový čas.")
        if wake_time - now > MAX_HORIZON_SECONDS + 60.0:
            raise HTTPException(status_code=400, detail="Noční plán podporuje horizont nejvýše 24 hodin.")
    elif wake is not None:
        try:
            wake_time = resolve_wake_time(now, wake)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        raise HTTPException(status_code=400, detail="Chybí čas probuzení. Použij parametr wake=HH:MM.")
    cache, last_packet = STORE.snapshot()
    state = build_state(now=now, cache=cache, last_packet=last_packet)
    try:
        plan = build_night_plan(
            cache, now, wake_time,
            optimizer_result=state.get("optimizer"), last_packet=last_packet,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    plan["wake_input"] = wake
    return json_safe(plan)


@app.post("/ingest")
async def ingest(packet: IngestPacket) -> dict[str, Any]:
    try:
        stored = STORE.ingest(packet)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail="Data paketu nejsou platný JSON objekt.") from exc
    MANAGER.broadcast(build_state())
    return {"ok": True, "stored": stored, "updatedKeys": packet.updatedKeys, "server_time": time.time()}


@app.post("/api/mock")
async def api_mock() -> dict[str, Any]:
    now = time.time()
    STORE.replace(mock_entities(), now)
    state = build_state()
    MANAGER.broadcast(state)
    return state


@app.post("/api/reset")
async def api_reset() -> dict[str, Any]:
    STORE.reset()
    state = build_state()
    MANAGER.broadcast(state)
    return state


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    await MANAGER.connect(websocket, build_state())
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await MANAGER.disconnect(websocket)
