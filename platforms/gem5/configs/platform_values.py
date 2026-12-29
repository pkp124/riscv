"""Limits, errors and value parsing shared by both platform formats."""

from __future__ import annotations

from typing import Any

CPU_TYPES = (
    "AtomicSimpleCPU",
    "TimingSimpleCPU",
    "MinorCPU",
    "DerivO3CPU",
)

DRAM_BASE = 0x80000000
MAX_CLUSTERS = 8
MAX_HARTS_PER_CLUSTER = 8
MAX_TOTAL_HARTS = 16

# DRAM type in a platform file -> gem5 class. One entry is one channel.
DRAM_TYPES = {
    "DDR4_2400": "DDR4_2400_16x4",
    "DDR5_6400": "DDR5_6400_4x8",
    "LPDDR5_6400": "LPDDR5_6400_1x16_BG_BL32",
}


class AmpError(ValueError):
    pass


def require(mapping: dict[str, Any], key: str, ctx: str) -> Any:
    if key not in mapping or mapping[key] is None:
        raise AmpError(f"{ctx}: missing required field '{key}'")
    return mapping[key]


def parse_int(value: Any) -> int:
    """Parse int from YAML/JSON (int, decimal string, or 0x hex string)."""
    if isinstance(value, bool):
        raise ValueError(f"boolean is not an integer: {value}")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip().replace("_", "")
        return int(text, 0)
    raise ValueError(f"cannot parse integer from {value!r}")


def parse_size_bytes(value: Any) -> int:
    """Parse a size like 128, 0x10000, 32kB, 128MB."""
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if not isinstance(value, str):
        raise ValueError(f"cannot parse size from {value!r}")
    text = value.strip().replace("_", "")
    units = (
        ("kib", 1024),
        ("kb", 1024),
        ("mib", 1024 * 1024),
        ("mb", 1024 * 1024),
        ("gib", 1024 * 1024 * 1024),
        ("gb", 1024 * 1024 * 1024),
        ("b", 1),
    )
    lower = text.lower()
    for suffix, mul in units:
        if lower.endswith(suffix):
            return parse_int(text[: -len(suffix)]) * mul
    return parse_int(text)


def isa_has_vector(isa: str) -> bool:
    return "v" in isa.lower().replace("rv64", "", 1).replace("rv32", "", 1)


def check_overlaps(ranges: list[tuple[str, int, int]]) -> None:
    """Reject (name, base, size) ranges that share an address."""
    for i, (aname, abase, asize) in enumerate(ranges):
        for bname, bbase, bsize in ranges[i + 1 :]:
            if abase < bbase + bsize and bbase < abase + asize:
                raise AmpError(f"address overlap: {aname} and {bname}")
