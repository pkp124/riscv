#!/usr/bin/env python3
"""
Schema 2 of the platform description: core classes, memory levels and DMA.

Checks a schema 2 file and turns it into the configuration that
amp_platform.normalize() returns for the older format, so that the gem5 script
and CMake handle both. This module does not import gem5 (m5).
"""

from __future__ import annotations

from typing import Any

from platform_values import (
    CPU_TYPES,
    DRAM_BASE,
    DRAM_TYPES,
    MAX_CLUSTERS,
    MAX_HARTS_PER_CLUSTER,
    MAX_TOTAL_HARTS,
    AmpError,
    check_overlaps,
    isa_has_vector,
    parse_int,
    parse_size_bytes,
    require,
)

KINDS = ("cache", "scratchpad", "dram")
SCOPES = ("core", "class", "system")
MAX_MEMORY_IDS = 64
DMA_REGISTER_BYTES = 4096

SECTION_KEYS = {"schema", "name", "description", "cores", "memory", "dma", "simulation"}
CORE_KEYS = {"id", "count", "isa", "vlen"}
LEVEL_KEYS = {
    "cache": {"kind", "per", "size", "latency", "next", "cores"},
    "scratchpad": {"id", "kind", "per", "size", "latency", "base", "stride", "cores"},
    "dram": {"id", "kind", "type", "channels", "base", "size"},
}
DMA_KEYS = {"id", "base", "channels", "programmed_by", "reaches", "coherent"}
GEM5_KEYS = {"cpu", "clock", "max_ticks"}


def _mapping(value: Any, ctx: str, allowed: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise AmpError(f"{ctx} must be a non-empty mapping")
    unknown = sorted(set(value) - allowed) if allowed else []
    if unknown:
        raise AmpError(f"{ctx}: unknown field '{unknown[0]}'")
    return value


def _choice(value: Any, allowed: tuple[str, ...], ctx: str) -> str:
    if value not in allowed:
        raise AmpError(f"{ctx} must be one of {', '.join(allowed)}, not '{value}'")
    return value


def _positive(value: Any, ctx: str) -> int:
    number = parse_int(value)
    if number < 1:
        raise AmpError(f"{ctx} must be at least 1")
    return number


def _id(mapping: dict[str, Any], ctx: str) -> int:
    number = parse_int(require(mapping, "id", ctx))
    if number < 0:
        raise AmpError(f"{ctx}.id must not be negative")
    return number


def _in_id_order(entries: list[dict[str, Any]], section: str) -> list[dict[str, Any]]:
    entries = sorted(entries, key=lambda entry: entry["id"])
    if [entry["id"] for entry in entries] != list(range(len(entries))):
        raise AmpError(f"{section}: ids must run from 0 without gaps or duplicates")
    return entries


def _names(value: Any, allowed: list[str], ctx: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise AmpError(f"{ctx} must be a non-empty list")
    for name in value:
        if name not in allowed:
            raise AmpError(f"{ctx}: '{name}' must be one of {', '.join(allowed)}")
    return value


def _clock_hz(text: str) -> int:
    for unit, scale in (("GHz", 10**9), ("MHz", 10**6)):
        if text.endswith(unit):
            return round(float(text[: -len(unit)]) * scale)
    raise AmpError(f"simulation.gem5.clock: cannot read '{text}', use a value such as 1GHz")


def _cores(raw: dict[str, Any]) -> list[dict[str, Any]]:
    classes = []
    for name, core in _mapping(require(raw, "cores", "system"), "cores").items():
        ctx = f"cores.{name}"
        _mapping(core, ctx, CORE_KEYS)
        count = _positive(require(core, "count", ctx), f"{ctx}.count")
        if count > MAX_HARTS_PER_CLUSTER:
            raise AmpError(f"{ctx}.count must be at most {MAX_HARTS_PER_CLUSTER}")
        isa = str(require(core, "isa", ctx)).lower()
        vector = isa_has_vector(isa)
        if vector != ("vlen" in core):
            raise AmpError(f"{ctx}: set vlen if, and only if, the ISA has the vector extension")
        vlen = parse_int(core["vlen"]) if vector else 0
        if vector and (vlen < 128 or vlen > 65536 or vlen & (vlen - 1)):
            raise AmpError(f"{ctx}.vlen must be a power of two from 128 to 65536, not {vlen}")
        classes.append(
            {
                "id": _id(core, ctx),
                "name": str(name),
                "role": "",
                "isa": isa,
                "vector": vector,
                "vlen": vlen,
                "harts": count,
                "scratchpad": None,
            }
        )
    if len(classes) > MAX_CLUSTERS:
        raise AmpError(f"at most {MAX_CLUSTERS} core classes are supported")
    classes = _in_id_order(classes, "cores")
    first_hart = 0
    for core in classes:
        core["hartid_base"] = first_hart
        first_hart += core["harts"]
    if first_hart > MAX_TOTAL_HARTS:
        raise AmpError(f"total harts {first_hart} exceeds {MAX_TOTAL_HARTS}")
    return classes


def _sizes(level: dict[str, Any], names: list[str], ctx: str) -> dict[str, int]:
    """Size in bytes for each core class that has this level."""
    size = require(level, "size", ctx)
    users = level.get("cores", list(size) if isinstance(size, dict) else names)
    _names(users, names, f"{ctx}.cores")
    if not isinstance(size, dict):
        size = {user: size for user in users}
    elif set(size) != set(users):
        raise AmpError(f"{ctx}: size and cores name different core classes")
    sizes = {user: parse_size_bytes(size[user]) for user in users}
    if min(sizes.values()) < 1:
        raise AmpError(f"{ctx}.size must be positive")
    return sizes


def _levels(raw: dict[str, Any], names: list[str]) -> list[dict[str, Any]]:
    memory = _mapping(require(raw, "memory", "system"), "memory")
    order = list(memory)
    levels = []
    for name, level in memory.items():
        ctx = f"memory.{name}"
        if not isinstance(level, dict):
            raise AmpError(f"{ctx} must be a mapping")
        kind = _choice(level.get("kind"), KINDS, f"{ctx}.kind")
        _mapping(level, ctx, LEVEL_KEYS[kind])

        scope = "system" if kind == "dram" else _choice(level.get("per"), SCOPES, f"{ctx}.per")
        entry = {
            "name": str(name),
            "kind": kind,
            "scope": scope,
            "latency": 0,
            "next": -1,
            "base": 0,
            "size": _sizes(level, names, ctx),
        }
        if kind != "dram":
            entry["latency"] = _positive(require(level, "latency", ctx), f"{ctx}.latency")
        if kind == "cache":
            target = require(level, "next", ctx)
            if target not in memory:
                raise AmpError(f"{ctx}.next: there is no level '{target}'")
            entry["next"] = order.index(target)
        else:
            entry["id"] = _id(level, ctx)
            entry["base"] = parse_int(require(level, "base", ctx))
            entry["stride"] = parse_size_bytes(level.get("stride", 0))
        if kind == "dram":
            entry["type"] = _choice(level.get("type"), tuple(DRAM_TYPES), f"{ctx}.type")
            entry["channels"] = _positive(level.get("channels", 1), f"{ctx}.channels")
            if entry["channels"] & (entry["channels"] - 1):
                raise AmpError(f"{ctx}.channels must be a power of two")
        if scope == "system" and len(set(entry["size"].values())) > 1:
            raise AmpError(f"{ctx}: a level shared by the system has a single size")
        levels.append(entry)
    return levels


def _regions(
    levels: list[dict[str, Any]], classes: list[dict[str, Any]], cycle_ns: float
) -> list[dict[str, Any]]:
    """Every physical scratchpad and DRAM region, in order of memory id.

    A level that is not shared has one copy per core or class. The copies take
    consecutive ids, and addresses that are `stride` apart.
    """
    regions = []
    for index, level in enumerate(levels):
        if level["kind"] == "cache":
            continue
        ctx = f"memory.{level['name']}"
        if level["scope"] == "system":
            owners = [(-1, max(level["size"].values()))]
        else:
            owners = [
                (owner, level["size"][c["name"]])
                for c in classes
                if c["name"] in level["size"]
                for owner in (
                    range(c["hartid_base"], c["hartid_base"] + c["harts"])
                    if level["scope"] == "core"
                    else [c["id"]]
                )
            ]
        if len(owners) > 1 and not level["stride"]:
            raise AmpError(f"{ctx}: set stride, because there are {len(owners)} copies")
        for copy, (owner, size) in enumerate(owners):
            regions.append(
                {
                    "id": level["id"] + copy,
                    "level": index,
                    "scope": level["scope"],
                    "owner": owner,
                    "name": level["name"] if owner < 0 else f"{level['name']}{copy}",
                    "base": level["base"] + copy * level["stride"],
                    "size": size,
                    "latency_ns": level["latency"] * cycle_ns,
                    "kind": "dram" if level["kind"] == "dram" else "sram",
                    "type": level.get("type"),
                    "channels": level.get("channels", 1),
                }
            )
    regions.sort(key=lambda region: region["id"])
    for first, second in zip(regions, regions[1:]):
        if first["id"] == second["id"]:
            raise AmpError(
                f"memory: {first['name']} and {second['name']} both have id {first['id']}"
            )
    if regions and regions[-1]["id"] >= MAX_MEMORY_IDS:
        raise AmpError(f"memory: {regions[-1]['name']} needs an id below {MAX_MEMORY_IDS}")
    return regions


def _dmas(
    raw: dict[str, Any],
    classes: list[dict[str, Any]],
    levels: list[dict[str, Any]],
    regions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if "dma" not in raw:
        return []
    targets = [lv["name"] for lv in levels if lv["kind"] != "cache"]
    dmas = []
    for name, engine in _mapping(raw["dma"], "dma").items():
        ctx = f"dma.{name}"
        _mapping(engine, ctx, DMA_KEYS)
        users = _names(
            require(engine, "programmed_by", ctx),
            [c["name"] for c in classes],
            f"{ctx}.programmed_by",
        )
        reaches = _names(require(engine, "reaches", ctx), targets, f"{ctx}.reaches")
        coherent = engine.get("coherent", False)
        if not isinstance(coherent, bool):
            raise AmpError(f"{ctx}.coherent must be true or false")
        dmas.append(
            {
                "id": _id(engine, ctx),
                "name": str(name),
                "base": parse_int(require(engine, "base", ctx)),
                "channels": _positive(engine.get("channels", 1), f"{ctx}.channels"),
                "coherent": coherent,
                "harts": [
                    hart
                    for c in classes
                    if c["name"] in users
                    for hart in range(c["hartid_base"], c["hartid_base"] + c["harts"])
                ],
                "memories": [
                    region["id"]
                    for region in regions
                    if levels[region["level"]]["name"] in reaches
                ],
            }
        )
    return _in_id_order(dmas, "dma")


def cache_path(levels: list[dict[str, Any]], class_name: str) -> list[dict[str, Any]]:
    """The caches between a core of this class and DRAM, nearest first."""
    caches = [lv for lv in levels if lv["kind"] == "cache" and class_name in lv["size"]]
    targets = [lv["next"] for lv in caches]
    firsts = [lv for lv in caches if levels.index(lv) not in targets]
    if not caches:
        return []
    if len(firsts) != 1:
        raise AmpError(f"memory: the caches of '{class_name}' must form a single chain")

    path = []
    level = firsts[0]
    while level["kind"] == "cache":
        if level in path:
            raise AmpError(f"memory.{level['name']}: 'next' forms a loop")
        if class_name not in level["size"]:
            raise AmpError(f"memory.{level['name']}: has no size for '{class_name}'")
        path.append(level)
        level = levels[level["next"]]
    if level["kind"] != "dram":
        raise AmpError(f"memory: the caches of '{class_name}' must lead to DRAM")
    if len(path) != len(caches):
        raise AmpError(f"memory: the caches of '{class_name}' must form a single chain")
    if path[0]["scope"] != "core":
        raise AmpError(f"memory.{path[0]['name']}: the first cache must be per core")
    ranks = [SCOPES.index(lv["scope"]) for lv in path]
    if ranks != sorted(ranks):
        raise AmpError(f"memory: a shared cache of '{class_name}' leads to a private one")
    return path


def normalize_v2(raw: dict[str, Any]) -> dict[str, Any]:
    _mapping(raw, "system", SECTION_KEYS)
    classes = _cores(raw)
    names = [c["name"] for c in classes]
    levels = _levels(raw, names)

    simulation = raw.get("simulation") or {}
    gem5 = simulation.get("gem5") or {}
    if gem5:
        _mapping(gem5, "simulation.gem5", GEM5_KEYS)
    clock = str(gem5.get("clock", "1GHz"))
    cycle_ns = 1e9 / _clock_hz(clock)
    cpu = gem5.get("cpu", "TimingSimpleCPU")
    for cluster in classes:
        ctx = "simulation.gem5.cpu"
        cpu_type = require(cpu, cluster["name"], ctx) if isinstance(cpu, dict) else cpu
        cluster["cpu_type"] = _choice(cpu_type, CPU_TYPES, ctx)
        cache_path(levels, cluster["name"])

    regions = _regions(levels, classes, cycle_ns)
    dmas = _dmas(raw, classes, levels, regions)
    ranges = [(f"memory.{r['name']}", r["base"], r["size"]) for r in regions]
    ranges += [(f"dma.{d['name']}", d["base"], DMA_REGISTER_BYTES) for d in dmas]
    check_overlaps(ranges)
    drams = [r for r in regions if r["kind"] == "dram"]
    if len(drams) != 1 or drams[0]["base"] != DRAM_BASE:
        raise AmpError(f"memory must have exactly one DRAM level, at {DRAM_BASE:#x}")

    timing = any(c["cpu_type"] != "AtomicSimpleCPU" for c in classes)
    return {
        "schema": 2,
        "name": str(require(raw, "name", "system")),
        "description": str(raw.get("description", "")),
        "simulation": {
            "clock": clock,
            "mem_mode": "timing" if timing else "atomic",
            "max_ticks": parse_int(gem5.get("max_ticks", 10**12)),
        },
        "clusters": classes,
        "levels": levels,
        "shared_memory": regions,
        "dram": drams[0],
        "dmas": dmas,
        "peripherals": [],
        "num_harts": sum(c["harts"] for c in classes),
        "num_clusters": len(classes),
    }
