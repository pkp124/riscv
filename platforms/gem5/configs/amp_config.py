#!/usr/bin/env python3
"""
gem5 Full System AMP configuration for RISC-V.

Builds a heterogeneous multi-cluster system from a YAML platform
description (see platforms/gem5/platforms/*.yaml):

  - Per-cluster CPU model and hart count (scalar vs RVV ISA string)
  - Cache levels from the description: per core, per cluster or system wide
  - System interconnect (SystemXBar + IOXBar)
  - Private scratchpads, shared SRAM, DRAM
  - HiFive UART / CLINT / PLIC

Usage:
  gem5.opt amp_config.py --platform=amp_2cluster.yaml --cmd=app.elf
"""

from __future__ import annotations

import argparse
import os
import sys

import m5
from m5.objects import *

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)

from amp_platform import dump_summary, load_platform  # noqa: E402
from platform_values import DRAM_TYPES  # noqa: E402
from system_schema import cache_path  # noqa: E402


def parse_args():
    parser = argparse.ArgumentParser(
        description="gem5 RISC-V AMP full-system configuration"
    )
    parser.add_argument(
        "--platform",
        required=True,
        help="YAML/JSON AMP platform description",
    )
    parser.add_argument(
        "--cmd",
        "--kernel",
        required=True,
        help="Path to the bare-metal ELF binary",
    )
    parser.add_argument(
        "--cpu-type",
        default=None,
        choices=["AtomicSimpleCPU", "TimingSimpleCPU", "MinorCPU", "DerivO3CPU"],
        help="Override CPU model for every cluster",
    )
    parser.add_argument(
        "--max-ticks",
        type=int,
        default=None,
        help="Override maximum simulation ticks",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Force AtomicSimpleCPU on all clusters (no caches)",
    )
    return parser.parse_args()


def make_cache(size, assoc, tag_latency, data_latency, response_latency, mshrs, tgts):
    return Cache(
        size=f"{size}B",
        assoc=assoc,
        tag_latency=tag_latency,
        data_latency=data_latency,
        response_latency=response_latency,
        mshrs=mshrs,
        tgts_per_mshr=tgts,
    )


def build_caches(system, cfg):
    """Connect every core to memory through the cache levels it uses.

    The first level is split into instruction and data caches. Every other
    level has one cache per cluster or system, behind a crossbar that the
    level above plugs into. Shared caches are created when first needed.
    """
    entries = {}  # (level name, owner) -> crossbar in front of that cache

    def entry_port(path, depth, cluster, cpu):
        if depth == len(path):
            return system.membus.cpu_side_ports
        level = path[depth]
        owner = {
            "core": f"_{cpu.cpu_id}",
            "class": f"_{cfg['clusters'].index(cluster)}",
            "system": "",
        }[level["scope"]]
        key = level["name"] + owner
        if key not in entries:
            latency = level["latency"]
            cache = make_cache(
                level["size"][cluster["name"]],
                8 if depth == 1 else 16,
                latency,
                latency,
                min(latency, 10),
                20 if depth == 1 else 32,
                12,
            )
            entries[key] = L2XBar()
            cache.cpu_side = entries[key].mem_side_ports
            cache.mem_side = entry_port(path, depth + 1, cluster, cpu)
            setattr(system, f"{level['name']}bus{owner}", entries[key])
            setattr(system, f"{level['name']}cache{owner}", cache)
        return entries[key].cpu_side_ports

    for cluster in cfg["clusters"]:
        path = cache_path(cfg["levels"], cluster["name"])
        start = cluster["hartid_base"]
        for cpu in system.cpu[start : start + cluster["harts"]]:
            if not path:
                cpu.icache_port = system.membus.cpu_side_ports
                cpu.dcache_port = system.membus.cpu_side_ports
                continue
            first = path[0]
            size = first["size"][cluster["name"]]
            icache_size = first.get("icache_size", first["size"])[cluster["name"]]
            latency = first["latency"]
            next_port = entry_port(path, 1, cluster, cpu)
            cpu.icache = make_cache(icache_size, 2, 1, 1, 1, 4, 8)
            cpu.icache.cpu_side = cpu.icache_port
            cpu.icache.mem_side = next_port
            cpu.dcache = make_cache(size, 4, latency, latency, latency, 16, 8)
            cpu.dcache.cpu_side = cpu.dcache_port
            cpu.dcache.mem_side = next_port


def build_dram(system, index, region):
    """One controller per channel, with addresses interleaved every 256 bytes."""
    channels = region["channels"]
    bits = channels.bit_length() - 1
    for channel in range(channels):
        ctrl = MemCtrl()
        ctrl.dram = getattr(m5.objects, DRAM_TYPES[region["type"]])()
        ctrl.dram.range = AddrRange(
            start=region["base"],
            size=region["size"],
            intlvHighBit=8 + bits - 1 if bits else 0,
            intlvBits=bits,
            intlvMatch=channel,
        )
        ctrl.port = system.membus.mem_side_ports
        setattr(system, f"mem_ctrl_{index}_{channel}", ctrl)


def apply_isa(cpu, isa_str, vlen):
    """Set the ISA of one CPU. Errors stop the run: a core that quietly kept
    gem5's default VLEN would give wrong results."""
    isa_obj = cpu.isa[0]
    if hasattr(isa_obj, "riscv_profile"):
        # gem5 26.0 and later: the vector unit comes with the profile. RVA23,
        # the default, has it. RVA22 is the newest one without it.
        if not vlen:
            isa_obj.riscv_profile = "RVA22S64"
            isa_obj.extra_extensions = [
                e for e in isa_obj.extra_extensions if not str(e).startswith("Zv")
            ]
    else:
        isa_obj.riscv_type = "RV64" if "rv64" in isa_str else "RV32"
        isa_obj.enable_rvv = vlen > 0
    if vlen:
        isa_obj.vlen = vlen


def build_system(cfg, binary, cpu_override, fast):
    system = RiscvSystem()
    system.clk_domain = SrcClockDomain()
    system.clk_domain.clock = cfg["simulation"]["clock"]
    system.clk_domain.voltage_domain = VoltageDomain()

    clusters = cfg["clusters"]
    if any(r.get("scope", "system") != "system" for r in cfg["shared_memory"]):
        print("[gem5] Warning: private scratchpads sit on the system bus here, so they are")
        print("[gem5]          slower than described and every core can reach them")
    if cfg.get("dmas"):
        print("[gem5] Warning: DMA engines are described but not simulated yet")
    if fast:
        for cluster in clusters:
            cluster["cpu_type"] = "AtomicSimpleCPU"
    if cpu_override:
        for cluster in clusters:
            cluster["cpu_type"] = cpu_override

    needs_timing = any(c["cpu_type"] != "AtomicSimpleCPU" for c in clusters)
    system.mem_mode = "timing" if needs_timing else "atomic"

    mem_ranges = []
    for cluster in clusters:
        scratch = cluster["scratchpad"]
        if scratch:
            mem_ranges.append(AddrRange(start=scratch["base"], size=scratch["size"]))
    for region in cfg["shared_memory"]:
        mem_ranges.append(AddrRange(start=region["base"], size=region["size"]))
    system.mem_ranges = mem_ranges

    system.platform = HiFive()
    system.platform.terminal.outfile = "stdoutput"
    system.platform.rtc = RiscvRTC(frequency=Frequency("100MHz"))
    system.platform.clint.int_pin = system.platform.rtc.int_pin

    system.iobus = IOXBar()
    system.membus = SystemXBar()
    # A core may speculatively fetch from an address that nothing answers.
    # This device returns an error for those, where gem5 would otherwise stop.
    system.membus.badaddr_responder = BadAddr()
    system.membus.default = system.membus.badaddr_responder.pio
    system.system_port = system.membus.cpu_side_ports

    pci_host = system.platform.pci_host
    if hasattr(pci_host, "connect_upper_bus"):
        # gem5 26.0 and later: the PCI host owns its internal bus
        pci_host.internal_connect()
        pci_host.connect_upper_bus(system.iobus, True)
    else:
        system.iobus.cpu_side_ports = pci_host.up_request_port()
        system.iobus.mem_side_ports = pci_host.up_response_port()
        system.platform.pci_bus.cpu_side_ports = pci_host.down_request_port()
        system.platform.pci_bus.default = pci_host.down_response_port()
        system.platform.pci_bus.config_error_port = pci_host.config_error.pio

    system.bridge = Bridge(delay="50ns")
    system.bridge.mem_side_port = system.iobus.cpu_side_ports
    system.bridge.cpu_side_port = system.membus.mem_side_ports
    system.bridge.ranges = system.platform._off_chip_ranges()

    system.platform.attachOnChipIO(system.membus)
    system.platform.attachOffChipIO(system.iobus)
    system.platform.attachPlic()
    system.platform.setNumCores(cfg["num_harts"])

    cpus = []
    for cluster in clusters:
        cpu_class = getattr(m5.objects, cluster["cpu_type"])
        for local in range(cluster["harts"]):
            cpu = cpu_class()
            cpu.cpu_id = cluster["hartid_base"] + local
            cpu.createInterruptController()
            cpu.createThreads()
            apply_isa(cpu, cluster["isa"], cluster["vlen"])
            cpus.append(cpu)
    system.cpu = cpus

    uncacheable = [
        *system.platform._on_chip_ranges(),
        *system.platform._off_chip_ranges(),
    ]
    for cluster in clusters:
        scratch = cluster["scratchpad"]
        if scratch:
            uncacheable.append(AddrRange(start=scratch["base"], size=scratch["size"]))
    for region in cfg["shared_memory"]:
        if region["kind"] == "sram":
            uncacheable.append(AddrRange(start=region["base"], size=region["size"]))
    for cpu in system.cpu:
        cpu.mmu.pma_checker = PMAChecker(uncacheable=uncacheable)

    if needs_timing:
        build_caches(system, cfg)
    else:
        for cpu in system.cpu:
            cpu.icache_port = system.membus.cpu_side_ports
            cpu.dcache_port = system.membus.cpu_side_ports

    for index, cluster in enumerate(clusters):
        scratch = cluster["scratchpad"]
        if not scratch:
            continue
        mem = SimpleMemory(
            latency=f"{scratch['latency_ns']}ns",
            range=AddrRange(start=scratch["base"], size=scratch["size"]),
        )
        mem.port = system.membus.mem_side_ports
        setattr(system, f"scratch_{index}", mem)

    for index, region in enumerate(cfg["shared_memory"]):
        addr = AddrRange(start=region["base"], size=region["size"])
        if region["kind"] in ("ddr4", "dram"):
            build_dram(system, index, region)
        else:
            mem = SimpleMemory(
                latency=f"{region['latency_ns']}ns",
                range=addr,
            )
            mem.port = system.membus.mem_side_ports
            setattr(system, f"shared_mem_{index}", mem)

    dram_ranges = [
        AddrRange(start=r["base"], size=r["size"])
        for r in cfg["shared_memory"]
        if r["kind"] in ("ddr4", "dram")
    ]
    system.iobridge = Bridge(delay="50ns", ranges=dram_ranges or system.mem_ranges)
    system.iobridge.cpu_side_port = system.iobus.mem_side_ports
    system.iobridge.mem_side_port = system.membus.cpu_side_ports

    system.workload = RiscvBareMetal()
    system.workload.bootloader = binary
    return system


def main():
    args = parse_args()
    if not os.path.exists(args.cmd):
        print(f"Error: Binary not found: {args.cmd}", file=sys.stderr)
        sys.exit(1)
    if not os.path.exists(args.platform):
        # Allow a basename relative to platforms/gem5/platforms
        candidate = os.path.join(
            os.path.dirname(THIS_DIR), "platforms", os.path.basename(args.platform)
        )
        if os.path.exists(candidate):
            args.platform = candidate
        else:
            print(f"Error: Platform file not found: {args.platform}", file=sys.stderr)
            sys.exit(1)

    cfg = load_platform(args.platform)
    max_ticks = args.max_ticks or cfg["simulation"]["max_ticks"]

    print(dump_summary(cfg))
    print()

    system = build_system(cfg, args.cmd, args.cpu_type, args.fast)
    root = Root(full_system=True, system=system)
    m5.instantiate()

    print("[gem5] Starting AMP FS simulation:")
    print(f"[gem5]   Binary:    {args.cmd}")
    print(f"[gem5]   Platform:  {args.platform}")
    print(f"[gem5]   Harts:     {cfg['num_harts']}")
    print(f"[gem5]   Max Ticks: {max_ticks}")
    print()

    exit_event = m5.simulate(max_ticks)

    print()
    print(f"[gem5] Simulation finished at tick {m5.curTick()}")
    print(f"[gem5] Exit cause: {exit_event.getCause()}")
    print(f"[gem5] Exit code:  {exit_event.getCode()}")
    stats_file = os.path.join(m5.options.outdir, "stats.txt")
    if os.path.exists(stats_file):
        print(f"[gem5] Stats file: {stats_file}")
    sys.exit(exit_event.getCode())


# gem5 executes config scripts by loading them; do not gate on __name__.
main()
