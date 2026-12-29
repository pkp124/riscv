"""Writes the C tables and linker memory map that MoeV firmware is built with."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from platform_values import AmpError

KINDS = {
    "cache": "MOEV_MEM_CACHE",
    "scratchpad": "MOEV_MEM_SCRATCHPAD",
    "dram": "MOEV_MEM_DRAM",
}
SCOPES = {"core": "MOEV_PER_CORE", "class": "MOEV_PER_CLASS", "system": "MOEV_PER_SYSTEM"}

HEADER = """\
/* Generated from the platform description '{name}'. Do not edit. */
#ifndef MOEV_PLATFORM_H
#define MOEV_PLATFORM_H

#define MOEV_NUM_CLASSES {classes}
#define MOEV_NUM_HARTS {harts}
#define MOEV_NUM_LEVELS {levels}
#define MOEV_NUM_REGIONS {regions}
#define MOEV_NUM_DMAS {dmas}

#ifndef __ASSEMBLER__
#include <stdint.h>

enum moev_mem_kind {{ MOEV_MEM_CACHE, MOEV_MEM_SCRATCHPAD, MOEV_MEM_DRAM }};
enum moev_mem_scope {{ MOEV_PER_CORE, MOEV_PER_CLASS, MOEV_PER_SYSTEM }};

/* One multicore processor. Its id is its index in moev_classes. */
typedef struct {{
    const char *name;
    uint32_t vlen_bits; /* 0 without the vector extension */
    uint32_t first_hart; /* harts of a class are contiguous */
    uint32_t num_harts;
}} moev_core_class;

typedef struct {{
    uint32_t processor; /* processor id */
    uint32_t core; /* core id inside that processor */
}} moev_core;

typedef struct {{
    const char *name;
    enum moev_mem_kind kind;
    enum moev_mem_scope scope;
    uint32_t latency_cycles; /* 0 if not given */
    int32_t next; /* index of the next level, or -1 */
    uint64_t base; /* 0 for caches */
    uint64_t size[MOEV_NUM_CLASSES]; /* in bytes, 0 if the class does not have it */
}} moev_mem_level;

/* One physical scratchpad or DRAM region. */
typedef struct {{
    uint32_t id; /* memory id */
    uint32_t level; /* index into moev_levels */
    int32_t owner; /* hart, processor or -1, following the scope of the level */
    uint64_t base; /* system address, the same for cores and DMA */
    uint64_t size;
}} moev_region;

typedef struct {{
    const char *name;
    uint32_t id;
    uint64_t base; /* control registers */
    uint32_t channels;
    uint32_t coherent; /* 0: software must clean and invalidate cache lines */
    uint64_t hart_mask; /* bit h: hart h may program it */
    uint64_t memory_mask; /* bit m: it reaches memory id m */
}} moev_dma;

extern const moev_core_class moev_classes[MOEV_NUM_CLASSES];
extern const moev_core moev_cores[MOEV_NUM_HARTS]; /* indexed by hart id */
extern const moev_mem_level moev_levels[MOEV_NUM_LEVELS];
extern const moev_region moev_regions[MOEV_NUM_REGIONS];
#if MOEV_NUM_DMAS > 0
extern const moev_dma moev_dmas[MOEV_NUM_DMAS];
#endif
#endif /* __ASSEMBLER__ */

#endif
"""


def _mask(bits: list[int]) -> str:
    return f"{sum(1 << bit for bit in bits):#x}"


def _source(cfg: dict[str, Any]) -> str:
    lines = [
        f"/* Generated from the platform description '{cfg['name']}'. Do not edit. */",
        '#include "moev_platform.h"',
        "",
        "const moev_core_class moev_classes[MOEV_NUM_CLASSES] = {",
    ]
    for core in cfg["clusters"]:
        lines.append(
            f'    {{"{core["name"]}", {core["vlen"]}, {core["hartid_base"]}, {core["harts"]}}},'
        )
    lines += ["};", "", "const moev_core moev_cores[MOEV_NUM_HARTS] = {"]
    for core in cfg["clusters"]:
        lines += [f"    {{{core['id']}, {index}}}," for index in range(core["harts"])]
    lines += ["};", "", "const moev_mem_level moev_levels[MOEV_NUM_LEVELS] = {"]
    for level in cfg["levels"]:
        sizes = ", ".join(str(level["size"].get(core["name"], 0)) for core in cfg["clusters"])
        lines.append(
            f'    {{"{level["name"]}", {KINDS[level["kind"]]}, {SCOPES[level["scope"]]}, '
            f"{level['latency']}, {level['next']}, {level['base']:#x}, {{{sizes}}}}},"
        )
    lines += ["};", "", "const moev_region moev_regions[MOEV_NUM_REGIONS] = {"]
    for region in cfg["shared_memory"]:
        lines.append(
            f"    {{{region['id']}, {region['level']}, {region['owner']}, "
            f"{region['base']:#x}, {region['size']}}},"
        )
    if cfg["dmas"]:
        lines += ["};", "", "const moev_dma moev_dmas[MOEV_NUM_DMAS] = {"]
    for dma in cfg["dmas"]:
        lines.append(
            f'    {{"{dma["name"]}", {dma["id"]}, {dma["base"]:#x}, {dma["channels"]}, '
            f"{int(dma['coherent'])}, {_mask(dma['harts'])}, {_mask(dma['memories'])}}},"
        )
    return "\n".join([*lines, "};", ""])


def write_platform_files(cfg: dict[str, Any], directory: str | Path) -> None:
    if cfg["schema"] != 2:
        raise AmpError("generated files need a platform description with 'schema: 2'")
    out = Path(directory)
    out.mkdir(parents=True, exist_ok=True)
    dram = cfg["dram"]
    files = {
        "moev_platform.h": HEADER.format(
            name=cfg["name"],
            classes=len(cfg["clusters"]),
            harts=cfg["num_harts"],
            levels=len(cfg["levels"]),
            regions=len(cfg["shared_memory"]),
            dmas=len(cfg["dmas"]),
        ),
        "moev_platform.c": _source(cfg),
        "moev_memory.ld": (
            f"/* Generated from the platform description '{cfg['name']}'. Do not edit. */\n"
            f"MEMORY {{ RAM (rwx) : ORIGIN = {dram['base']:#x}, LENGTH = {dram['size']:#x} }}\n"
        ),
    }
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")
