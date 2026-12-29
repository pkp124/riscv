# gem5 AMP Full-System Platform

This directory contains **gem5 Full System** configurations for RISC-V, including
asymmetric multiprocessing (AMP).

AMP is implemented **on gem5**, not SystemC. gem5 already models:

- Heterogeneous CPU clusters (different models and ISA strings per cluster)
- Multi-level caches (per core, per cluster or shared by the system)
- A system interconnect (`SystemXBar` + `IOXBar`)
- DRAM (DDR4) plus faster scratchpad / shared SRAM
- UART, CLINT, and PLIC via the HiFive platform

A SystemC + Spike virtual platform remains documented in
[`docs/07-systemc-amp-platform.md`](../../docs/07-systemc-amp-platform.md) as a
future ISS-integration path. It is not required to run AMP simulations today.

## System description

A file with `schema: 2` names the core classes and the memory levels. Use it for
new platforms. Scaling up means changing a `count`.

```yaml
schema: 2
name: amp_1n1w

cores:
  narrow: { id: 0, count: 1, isa: rv64gcv, vlen: 256 }
  wide:   { id: 1, count: 1, isa: rv64gcv, vlen: 1024 }

memory:
  l1:   { kind: cache, per: core,   size: 32kB, latency: 2, next: l2 }
  l2:   { kind: cache, per: class,  size: { narrow: 256kB, wide: 512kB }, latency: 10, next: l3 }
  l3:   { kind: cache, per: system, size: 2MB, latency: 30, next: dram }
  dram: { id: 0, kind: dram, type: LPDDR5_6400, channels: 2, base: 0x80000000, size: 1GB }

simulation:
  gem5: { cpu: MinorCPU, clock: 1GHz }
```

- **Ids:** each entry under `cores` is one multicore processor. Processor ids run
  from 0 without gaps, and harts are numbered through the processors in id order.
  Memory ids are for scratchpads and DRAM. They are unique and below 64.
- **Latencies** are in cycles.
- **`per`** is `core`, `class` or `system`.
- **`next`** names the level that a cache fills from. The first cache must be per
  core. Its size and latency apply to data; gem5 adds an instruction cache of the
  same size with a latency of 1.
- **`size`** is one value, or one per core class. A class left out does not have
  that level. `cores: [wide]` does the same for a single size.
- **`dram`** types are `DDR4_2400`, `DDR5_6400` and `LPDDR5_6400`. The number of
  channels must be a power of two.
- **`scratchpad`** levels need a `base` address. With one copy per core or class,
  they also need a `stride`, the distance between copies. Copies take consecutive
  memory ids.

An optional `dma` section describes DMA engines: where their registers are, which
processors may program them and which memories they reach.

```yaml
dma:
  dma0: { id: 0, base: 0x10100000, channels: 2, programmed_by: [wide], reaches: [dram], coherent: false }
```

gem5 does not simulate DMA engines yet, and it puts private scratchpads on the
system bus. It prints a warning in both cases.

`platforms/amp_1n.yaml` and `platforms/amp_1n1w.yaml` are complete examples. The
Phase 8 firmware needs two classes and a shared scratchpad, so it runs on the
second one.

`--generate` writes the tables that firmware needs, so that it does not repeat
the description: `moev_platform.h` and `.c` with the processors, cores, memories and
DMA engines, and `moev_memory.ld` with the RAM region.

```bash
python3 platforms/gem5/configs/amp_platform.py --generate build/generated \
    platforms/gem5/platforms/amp_1n1w.yaml
```

## Older format

Files without a `schema` field have an L1 and an L2 with fixed latencies and one
DDR4 channel. They still work. Edit a file under `platforms/` to choose:

| Field | Controls |
|-------|----------|
| `clusters[].harts` | How many AMP harts in that cluster |
| `clusters[].isa` | `rv64gc` (scalar) or `rv64gcv` (vector) |
| `clusters[].cpu_type` | `AtomicSimpleCPU`, `TimingSimpleCPU`, `MinorCPU`, `DerivO3CPU` |
| `clusters[].l1i_size` / `l1d_size` / `l2_size` | Cache hierarchy |
| `clusters[].scratchpad` | Private fast SRAM (base, size, latency) |
| `shared_memory` | Shared SRAM mailbox region + DDR4 DRAM |
| `peripherals` | UART, CLINT, PLIC (wired through HiFive) |

Shipped examples:

- `platforms/amp_2cluster.yaml` — 2× TimingSimpleCPU (scalar) + 2× MinorCPU (RVV ISA)
- `platforms/amp_scalar_rvv.yaml` — 1 scalar hart + 1 RVV hart
- `platforms/amp_4cluster.yaml` — four mixed clusters

Validate without gem5:

```bash
python3 platforms/gem5/configs/amp_platform.py --dump \
    platforms/gem5/platforms/amp_2cluster.yaml
```

## Build and run

```bash
cmake --preset gem5-amp
cmake --build build/gem5-amp

# Requires gem5.opt (see scripts/setup-simulators.sh / the devcontainer)
gem5.opt platforms/gem5/configs/amp_config.py \
    --platform=platforms/gem5/platforms/amp_2cluster.yaml \
    --cmd=build/gem5-amp/bin/app
```

`--fast` forces `AtomicSimpleCPU` on every cluster (no caches; quicker smoke tests).

Firmware is a **single ELF**. Hart 0 is the cluster-0 leader; other harts
identify their cluster from `mhartid` ranges generated from the YAML file.

## Tests

```bash
ctest --test-dir build/gem5-amp -L phase8 --output-on-failure
```

YAML schema tests run even when gem5 is not installed. Boot / mailbox / full
AMP CTests run only when `gem5.opt` is on `PATH`.
