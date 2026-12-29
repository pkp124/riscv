#!/usr/bin/env python3
"""
AMP platform description loader.

Reads a YAML (or JSON) AMP topology and validates:
  - cluster count, per-cluster hart counts and ISA
  - unique, non-overlapping memory and scratchpad ranges
  - required DRAM region at 0x80000000

Files with "schema: 2" describe core classes and named memory levels instead.
system_schema.py checks those. Both formats give the same configuration.

This module does not import gem5 (m5), so it can be unit-tested and used
from CMake at configure time.

Usage:
  python3 amp_platform.py --validate platforms/gem5/platforms/amp_2cluster.yaml
  python3 amp_platform.py --dump platforms/gem5/platforms/amp_2cluster.yaml
  python3 amp_platform.py --generate build/generated platforms/gem5/platforms/amp_1n1w.yaml
  python3 amp_platform.py --cmake platforms/gem5/platforms/amp_2cluster.yaml
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from moev_header import write_platform_files
from platform_values import (
    CPU_TYPES,
    DRAM_BASE,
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
from system_schema import cache_path, normalize_v2


def _parse_simple_yaml(text: str) -> Any:
    """Minimal YAML subset parser for AMP platform files (indent maps/lists)."""
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        stripped = raw.split("#", 1)[0].rstrip()
        if not stripped.strip():
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        lines.append((indent, stripped.strip()))

    def split_flow(body: str) -> list[str]:
        """Split at the commas that are not inside nested brackets."""
        parts, depth, start = [], 0, 0
        for pos, char in enumerate(body):
            depth += (char in "{[") - (char in "}]")
            if char == "," and depth == 0:
                parts.append(body[start:pos])
                start = pos + 1
        return [part.strip() for part in [*parts, body[start:]] if part.strip()]

    def parse_scalar(token: str) -> Any:
        if token[:1] + token[-1:] == "[]":
            return [parse_scalar(part) for part in split_flow(token[1:-1])]
        if token[:1] + token[-1:] == "{}":
            pairs = [part.split(":", 1) for part in split_flow(token[1:-1])]
            if any(len(pair) != 2 for pair in pairs):
                raise ValueError(f"invalid YAML mapping: {token}")
            return {key.strip(): parse_scalar(val.strip()) for key, val in pairs}
        if token in ("null", "~", ""):
            return None
        if token in ("true", "True", "yes"):
            return True
        if token in ("false", "False", "no"):
            return False
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            return token[1:-1]
        try:
            return parse_int(token)
        except ValueError:
            return token

    def parse_block(index: int, indent: int) -> tuple[Any, int]:
        if index >= len(lines):
            return None, index
        _, content = lines[index]
        if content.startswith("- "):
            items: list[Any] = []
            while index < len(lines) and lines[index][0] == indent and lines[index][1].startswith(
                "- "
            ):
                item_indent, item = lines[index]
                payload = item[2:].strip()
                index += 1
                if payload == "" or (":" in payload and not payload.startswith("http")):
                    child_indent = indent + 2
                    if payload and ":" in payload:
                        key, val = payload.split(":", 1)
                        key = key.strip()
                        val = val.strip()
                        node: dict[str, Any] = {}
                        if val:
                            node[key] = parse_scalar(val)
                        if index < len(lines) and lines[index][0] >= child_indent:
                            nested, index = parse_block(index, lines[index][0])
                            if isinstance(nested, dict):
                                node.update(nested)
                            elif key not in node:
                                node[key] = nested
                        items.append(node)
                    else:
                        nested, index = parse_block(index, child_indent)
                        items.append(nested)
                else:
                    items.append(parse_scalar(payload))
            return items, index

        mapping: dict[str, Any] = {}
        while index < len(lines) and lines[index][0] == indent:
            _, content = lines[index]
            if content.startswith("- "):
                break
            if ":" not in content:
                raise ValueError(f"invalid YAML line: {content}")
            key, val = content.split(":", 1)
            key = key.strip()
            val = val.strip()
            index += 1
            if val:
                mapping[key] = parse_scalar(val)
            else:
                if index < len(lines) and lines[index][0] > indent:
                    nested, index = parse_block(index, lines[index][0])
                    mapping[key] = nested
                else:
                    mapping[key] = None
        return mapping, index

    if not lines:
        return {}
    value, _ = parse_block(0, lines[0][0])
    return value


def load_raw(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(text)
        except ImportError:
            data = _parse_simple_yaml(text)
    if not isinstance(data, dict):
        raise ValueError("platform file must contain a mapping")
    if "platform" in data and isinstance(data["platform"], dict):
        return data["platform"]
    return data


def v1_cache_levels(clusters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The fixed L1 and L2 of schema 1, described as schema 2 levels."""

    def cache(name: str, scope: str, key: str, latency: int, following: int) -> dict[str, Any]:
        return {
            "name": name,
            "kind": "cache",
            "scope": scope,
            "latency": latency,
            "next": following,
            "base": 0,
            "size": {c["name"]: parse_size_bytes(c[key]) for c in clusters},
        }

    l1 = cache("l1", "core", "l1d_size", 2, 1)
    l1["icache_size"] = {c["name"]: parse_size_bytes(c["l1i_size"]) for c in clusters}
    l2 = cache("l2", "class", "l2_size", 10, 2)
    dram = {"name": "dram", "kind": "dram", "scope": "system", "size": {}}
    return [l1, l2, dram]


def normalize(raw: dict[str, Any]) -> dict[str, Any]:
    name = str(require(raw, "name", "platform"))
    simulation = raw.get("simulation") or {}
    clusters_in = require(raw, "clusters", "platform")
    if not isinstance(clusters_in, list) or not clusters_in:
        raise AmpError("platform.clusters must be a non-empty list")
    if len(clusters_in) > MAX_CLUSTERS:
        raise AmpError(f"at most {MAX_CLUSTERS} clusters are supported")

    clusters: list[dict[str, Any]] = []
    hart_base = 0
    ranges: list[tuple[str, int, int]] = []

    for index, cluster in enumerate(clusters_in):
        if not isinstance(cluster, dict):
            raise AmpError(f"clusters[{index}] must be a mapping")
        ctx = f"clusters[{index}]"
        n_harts = parse_int(require(cluster, "harts", ctx))
        if n_harts < 1 or n_harts > MAX_HARTS_PER_CLUSTER:
            raise AmpError(f"{ctx}.harts must be 1..{MAX_HARTS_PER_CLUSTER}")
        cpu_type = str(cluster.get("cpu_type", "TimingSimpleCPU"))
        if cpu_type not in CPU_TYPES:
            raise AmpError(f"{ctx}.cpu_type must be one of {CPU_TYPES}")
        isa = str(cluster.get("isa", "rv64gc")).lower()
        scratch_in = cluster.get("scratchpad") or {}
        scratch = None
        if scratch_in:
            sctx = f"{ctx}.scratchpad"
            sbase = parse_int(require(scratch_in, "base", sctx))
            ssize = parse_size_bytes(require(scratch_in, "size", sctx))
            scratch = {
                "name": str(scratch_in.get("name", f"scratch{index}")),
                "base": sbase,
                "size": ssize,
                "latency_ns": parse_int(scratch_in.get("latency_ns", 2)),
            }
            ranges.append((f"{ctx} scratchpad", sbase, ssize))

        clusters.append(
            {
                "name": str(cluster.get("name", f"cluster{index}")),
                "role": str(cluster.get("role", "application")),
                "isa": isa,
                "vector": isa_has_vector(isa),
                "vlen": parse_int(cluster.get("vlen", 256)) if isa_has_vector(isa) else 0,
                "harts": n_harts,
                "hartid_base": hart_base,
                "cpu_type": cpu_type,
                "l1i_size": str(cluster.get("l1i_size", "32kB")),
                "l1d_size": str(cluster.get("l1d_size", "32kB")),
                "l2_size": str(cluster.get("l2_size", "256kB")),
                "scratchpad": scratch,
            }
        )
        hart_base += n_harts

    if len({c["name"] for c in clusters}) != len(clusters):
        raise AmpError("cluster names must be unique")
    if hart_base > MAX_TOTAL_HARTS:
        raise AmpError(f"total harts {hart_base} exceeds {MAX_TOTAL_HARTS}")

    shared_in = raw.get("shared_memory") or []
    if not isinstance(shared_in, list):
        raise AmpError("shared_memory must be a list")
    shared: list[dict[str, Any]] = []
    dram = None
    for index, region in enumerate(shared_in):
        if not isinstance(region, dict):
            raise AmpError(f"shared_memory[{index}] must be a mapping")
        ctx = f"shared_memory[{index}]"
        base = parse_int(require(region, "base", ctx))
        size = parse_size_bytes(require(region, "size", ctx))
        kind = str(region.get("kind", "sram")).lower()
        entry = {
            "name": str(region.get("name", f"mem{index}")),
            "base": base,
            "size": size,
            "latency_ns": parse_int(region.get("latency_ns", 50 if kind == "ddr4" else 5)),
            "kind": kind,
            "type": "DDR4_2400",
            "channels": 1,
        }
        shared.append(entry)
        ranges.append((ctx, base, size))
        if kind in ("ddr4", "dram") or base == DRAM_BASE:
            dram = entry

    if dram is None:
        raise AmpError("shared_memory must include a DRAM region at 0x80000000")

    check_overlaps(ranges)

    peripherals = []
    for index, peri in enumerate(raw.get("peripherals") or []):
        if not isinstance(peri, dict):
            raise AmpError(f"peripherals[{index}] must be a mapping")
        peripherals.append(
            {
                "type": str(require(peri, "type", f"peripherals[{index}]")),
                "name": str(peri.get("name", f"peri{index}")),
                "base": parse_int(peri.get("base", 0)),
            }
        )

    needs_timing = any(c["cpu_type"] != "AtomicSimpleCPU" for c in clusters)
    mem_mode = str(simulation.get("mem_mode", "timing" if needs_timing else "atomic"))
    if needs_timing and mem_mode == "atomic":
        mem_mode = "timing"

    return {
        "name": name,
        "description": str(raw.get("description", "")),
        "simulation": {
            "clock": str(simulation.get("clock", "1GHz")),
            "mem_mode": mem_mode,
            "max_ticks": parse_int(simulation.get("max_ticks", 10000000000)),
        },
        "schema": 1,
        "clusters": clusters,
        "levels": v1_cache_levels(clusters),
        "shared_memory": shared,
        "dram": dram,
        "peripherals": peripherals,
        "num_harts": hart_base,
        "num_clusters": len(clusters),
    }


def load_platform(path: str | Path) -> dict[str, Any]:
    raw = load_raw(path)
    schema = raw.get("schema", 1)
    if schema == 2:
        return normalize_v2(raw)
    if schema != 1:
        raise AmpError(f"schema must be 1 or 2, not {schema}")
    return normalize(raw)


def cmake_defines(cfg: dict[str, Any]) -> dict[str, str]:
    defs = {
        "NUM_HARTS": str(cfg["num_harts"]),
        "AMP_NUM_CLUSTERS": str(cfg["num_clusters"]),
        "AMP_SHARED_SRAM_BASE": "0x0",
        "AMP_SHARED_SRAM_SIZE": "0",
        "AMP_DRAM_BASE": hex(cfg["dram"]["base"]),
        "AMP_DRAM_SIZE": hex(cfg["dram"]["size"]),
    }
    for region in cfg["shared_memory"]:
        if region["kind"] == "sram" and region.get("scope", "system") == "system":
            defs["AMP_SHARED_SRAM_BASE"] = hex(region["base"])
            defs["AMP_SHARED_SRAM_SIZE"] = hex(region["size"])
            break
    for index, cluster in enumerate(cfg["clusters"]):
        defs[f"AMP_CLUSTER{index}_HARTS"] = str(cluster["harts"])
        defs[f"AMP_CLUSTER{index}_HARTID_BASE"] = str(cluster["hartid_base"])
        defs[f"AMP_CLUSTER{index}_VECTOR"] = "1" if cluster["vector"] else "0"
        defs[f"AMP_CLUSTER{index}_VLEN"] = str(cluster["vlen"])
        scratch = cluster["scratchpad"]
        if scratch:
            defs[f"AMP_CLUSTER{index}_SCRATCH_BASE"] = hex(scratch["base"])
            defs[f"AMP_CLUSTER{index}_SCRATCH_SIZE"] = hex(scratch["size"])
        else:
            defs[f"AMP_CLUSTER{index}_SCRATCH_BASE"] = "0x0"
            defs[f"AMP_CLUSTER{index}_SCRATCH_SIZE"] = "0"
    for index in range(cfg["num_clusters"], MAX_CLUSTERS):
        defs[f"AMP_CLUSTER{index}_HARTS"] = "0"
        defs[f"AMP_CLUSTER{index}_HARTID_BASE"] = "0"
        defs[f"AMP_CLUSTER{index}_VECTOR"] = "0"
        defs[f"AMP_CLUSTER{index}_VLEN"] = "0"
        defs[f"AMP_CLUSTER{index}_SCRATCH_BASE"] = "0x0"
        defs[f"AMP_CLUSTER{index}_SCRATCH_SIZE"] = "0"
    return defs


def dump_summary(cfg: dict[str, Any]) -> str:
    lines = [
        f"[AMP] platform: {cfg['name']}",
        f"[AMP] clusters: {cfg['num_clusters']}",
        f"[AMP] total harts: {cfg['num_harts']}",
        f"[AMP] clock: {cfg['simulation']['clock']}",
        f"[AMP] mem_mode: {cfg['simulation']['mem_mode']}",
    ]
    for cluster in cfg["clusters"]:
        isa = cluster["isa"]
        extra = f" vlen={cluster['vlen']}" if cluster["vector"] else ""
        lines.append(
            f"[AMP] {cluster['name']}: {cluster['cpu_type']} isa={isa}{extra} "
            f"harts={cluster['harts']} hartid_base={cluster['hartid_base']} "
            f"role={cluster['role'] or '-'}"
        )
        caches = cache_path(cfg["levels"], cluster["name"])
        if caches:
            lines.append(
                "[AMP]   caches: "
                + ", ".join(
                    f"{lv['name']} {lv['size'][cluster['name']] // 1024}kB per {lv['scope']} "
                    f"({lv['latency']} cycles)"
                    for lv in caches
                )
            )
        scratch = cluster["scratchpad"]
        if scratch:
            lines.append(
                f"[AMP]   scratchpad {scratch['name']}: "
                f"{hex(scratch['base'])} size={hex(scratch['size'])} "
                f"latency={scratch['latency_ns']}ns"
            )
    for region in cfg["shared_memory"]:
        lines.append(
            f"[AMP] memory {region['name']}: {hex(region['base'])} "
            f"size={hex(region['size'])} "
            + (
                f"kind=dram type={region['type']} channels={region['channels']}"
                if region["kind"] in ("ddr4", "dram")
                else f"kind={region['kind']} latency={region['latency_ns']}ns"
            )
        )
    for dma in cfg.get("dmas", []):
        lines.append(
            f"[AMP] dma {dma['name']}: registers at {hex(dma['base'])} "
            f"harts={dma['harts']} memories={dma['memories']}"
        )
    for peri in cfg["peripherals"]:
        lines.append(f"[AMP] peripheral {peri['name']}: {peri['type']} @{hex(peri['base'])}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AMP platform YAML loader")
    parser.add_argument("path", help="YAML or JSON platform description")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--validate", action="store_true", help="validate and exit")
    group.add_argument("--dump", action="store_true", help="print topology summary")
    group.add_argument("--cmake", action="store_true", help="print KEY=VALUE for CMake")
    group.add_argument("--json", action="store_true", help="print normalized JSON")
    group.add_argument(
        "--generate",
        metavar="DIR",
        help="write moev_platform.h, moev_platform.c and moev_memory.ld to DIR (schema 2)",
    )
    args = parser.parse_args(argv)

    try:
        cfg = load_platform(args.path)
        if args.generate:
            write_platform_files(cfg, args.generate)
            return 0
    except (OSError, AmpError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.cmake:
        for key, value in cmake_defines(cfg).items():
            print(f"{key}={value}")
        return 0
    if args.json:
        print(json.dumps(cfg, indent=2, sort_keys=True))
        return 0

    print(dump_summary(cfg))
    if args.validate or args.dump:
        print("[AMP] YAML validation: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
