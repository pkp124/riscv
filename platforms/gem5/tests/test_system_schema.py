#!/usr/bin/env python3
"""Unit tests for schema 2 platform descriptions (no gem5 required)."""

from __future__ import annotations

import copy
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(THIS_DIR.parent / "configs"))

from amp_platform import _parse_simple_yaml, cmake_defines, load_platform, load_raw  # noqa: E402
from moev_header import write_platform_files  # noqa: E402
from platform_values import AmpError  # noqa: E402
from system_schema import cache_path, normalize_v2  # noqa: E402

PLATFORMS = THIS_DIR.parent / "platforms"
TWO_CORES = PLATFORMS / "amp_1n1w.yaml"


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.raw = copy.deepcopy(load_raw(TWO_CORES))

    def assert_rejected(self, message):
        with self.assertRaisesRegex(AmpError, message):
            normalize_v2(self.raw)

    def test_two_core_system(self):
        cfg = load_platform(TWO_CORES)
        self.assertEqual([c["vlen"] for c in cfg["clusters"]], [256, 1024])
        self.assertEqual([c["hartid_base"] for c in cfg["clusters"]], [0, 1])
        for name, l2_size in (("narrow", 256 * 1024), ("wide", 512 * 1024)):
            path = cache_path(cfg["levels"], name)
            self.assertEqual([lv["name"] for lv in path], ["l1", "l2", "l3"])
            self.assertEqual(path[1]["size"][name], l2_size)
        self.assertEqual(cfg["dram"]["type"], "LPDDR5_6400")
        self.assertEqual(cfg["dram"]["channels"], 2)

    def test_scaling_is_a_count(self):
        self.raw["cores"]["narrow"]["count"] = 8
        self.raw["cores"]["wide"]["count"] = 8
        cfg = normalize_v2(self.raw)
        self.assertEqual(cfg["num_harts"], 16)
        self.assertEqual(cfg["clusters"][1]["hartid_base"], 8)

    def test_level_can_belong_to_one_class(self):
        self.raw["memory"]["l2"]["size"] = {"wide": "512kB"}
        self.raw["memory"]["l1"] = {
            "kind": "cache", "per": "core", "size": "32kB", "latency": 2, "next": "l2",
            "cores": ["wide"],
        }
        self.raw["memory"]["l1n"] = {
            "kind": "cache", "per": "core", "size": "32kB", "latency": 2, "next": "l3",
            "cores": ["narrow"],
        }
        levels = normalize_v2(self.raw)["levels"]
        self.assertEqual([lv["name"] for lv in cache_path(levels, "narrow")], ["l1n", "l3"])
        self.assertEqual([lv["name"] for lv in cache_path(levels, "wide")], ["l1", "l2", "l3"])

    def test_rejects_vlen_that_gem5_cannot_use(self):
        for vlen in (0, 64, 300, 131072):
            self.raw["cores"]["wide"]["vlen"] = vlen
            self.assert_rejected("cores.wide.vlen must be a power of two")

    def test_rejects_vlen_without_vector_isa(self):
        self.raw["cores"]["wide"]["isa"] = "rv64gc"
        self.assert_rejected("set vlen if, and only if")

    def test_rejects_unknown_fields(self):
        self.raw["memory"]["l1"]["latencey"] = 3
        self.assert_rejected("memory.l1: unknown field 'latencey'")

    def test_rejects_unknown_next_level(self):
        self.raw["memory"]["l2"]["next"] = "l4"
        self.assert_rejected("there is no level 'l4'")

    def test_rejects_loops(self):
        self.raw["memory"]["l3"]["next"] = "l2"
        self.assert_rejected("loop|single chain")

    def test_rejects_shared_cache_in_front_of_private_one(self):
        self.raw["memory"]["l2"]["per"] = "system"
        self.raw["memory"]["l2"]["size"] = "512kB"
        self.raw["memory"]["l3"]["per"] = "class"
        self.assert_rejected("leads to a private one")

    def test_rejects_cache_that_skips_dram(self):
        self.raw["memory"]["l3"]["next"] = "mailbox"
        self.assert_rejected("must lead to DRAM")

    def test_rejects_size_for_unknown_class(self):
        self.raw["memory"]["l2"]["size"]["huge"] = "1MB"
        self.assert_rejected("'huge' must be one of narrow, wide")

    def test_rejects_overlap(self):
        self.raw["memory"]["mailbox"]["base"] = 0x80000000
        self.assert_rejected("address overlap")

    def test_rejects_channel_count_that_cannot_interleave(self):
        self.raw["memory"]["dram"]["channels"] = 3
        self.assert_rejected("power of two")

    def add_scratchpads_and_dma(self):
        self.raw["cores"]["narrow"]["count"] = 2
        self.raw["memory"]["tcm"] = {
            "id": 2, "kind": "scratchpad", "per": "core", "size": "256kB", "latency": 2,
            "base": 0x20000000, "stride": 0x01000000,
        }
        self.raw["dma"] = {
            "dma0": {
                "id": 0, "base": 0x10100000, "channels": 2, "programmed_by": ["wide"],
                "reaches": ["tcm", "dram"], "coherent": False,
            }
        }

    def test_each_core_gets_a_scratchpad_copy(self):
        self.add_scratchpads_and_dma()
        regions = normalize_v2(self.raw)["shared_memory"]
        self.assertEqual([r["id"] for r in regions], [0, 1, 2, 3, 4])
        self.assertEqual([r["owner"] for r in regions], [-1, -1, 0, 1, 2])
        self.assertEqual(regions[4]["base"], 0x22000000)

    def test_dma_masks(self):
        self.add_scratchpads_and_dma()
        dma = normalize_v2(self.raw)["dmas"][0]
        self.assertEqual(dma["harts"], [2])
        self.assertEqual(dma["memories"], [0, 2, 3, 4])

    def test_ids_set_the_order_not_the_file(self):
        self.raw["cores"] = {
            "wide": self.raw["cores"]["wide"], "narrow": self.raw["cores"]["narrow"],
        }
        clusters = normalize_v2(self.raw)["clusters"]
        self.assertEqual([c["name"] for c in clusters], ["narrow", "wide"])
        self.assertEqual([c["hartid_base"] for c in clusters], [0, 1])

    def test_rejects_bad_ids(self):
        self.add_scratchpads_and_dma()
        good = copy.deepcopy(self.raw)
        for section, name, value, message in (
            ("cores", "wide", 0, "without gaps or duplicates"),
            ("cores", "wide", 2, "without gaps or duplicates"),
            ("cores", "wide", None, "missing required field 'id'"),
            ("memory", "mailbox", 3, "both have id 3"),
            ("memory", "tcm", 62, "needs an id below 64"),
        ):
            self.raw = copy.deepcopy(good)
            self.raw[section][name]["id"] = value
            self.assert_rejected(message)

    def test_rejects_copies_without_stride(self):
        self.add_scratchpads_and_dma()
        del self.raw["memory"]["tcm"]["stride"]
        self.assert_rejected("set stride, because there are 3 copies")

    def test_rejects_dma_that_reaches_a_cache(self):
        self.add_scratchpads_and_dma()
        self.raw["dma"]["dma0"]["reaches"] = ["l2"]
        self.assert_rejected("dma.dma0.reaches: 'l2' must be one of")

    def test_cmake_defines_carry_vlen(self):
        defs = cmake_defines(load_platform(TWO_CORES))
        self.assertEqual(defs["NUM_HARTS"], "2")
        self.assertEqual(defs["AMP_CLUSTER1_VLEN"], "1024")
        self.assertEqual(defs["AMP_SHARED_SRAM_BASE"], "0x30000000")

    def test_reads_the_same_without_pyyaml(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is not installed")
        for path in PLATFORMS.glob("*.yaml"):
            text = path.read_text(encoding="utf-8")
            self.assertEqual(_parse_simple_yaml(text), yaml.safe_load(text), path.name)


class GeneratedFileTests(unittest.TestCase):
    def test_files_compile_and_describe_the_system(self):
        compiler = shutil.which("cc") or shutil.which("gcc")
        if not compiler:
            self.skipTest("no host C compiler")
        with tempfile.TemporaryDirectory() as tmp:
            raw = copy.deepcopy(load_raw(TWO_CORES))
            raw["dma"] = {
                "dma0": {
                    "id": 0, "base": 0x10100000, "programmed_by": ["wide"], "reaches": ["dram"],
                }
            }
            write_platform_files(normalize_v2(raw), tmp)
            main = Path(tmp) / "main.c"
            main.write_text(
                '#include "moev_platform.h"\n'
                "int main(void) {\n"
                "  const moev_mem_level *l2 = &moev_levels[1];\n"
                "  return !(MOEV_NUM_CLASSES == 2 && MOEV_NUM_HARTS == 2 &&\n"
                "           moev_classes[1].vlen_bits == 1024 &&\n"
                "           moev_classes[1].first_hart == 1 &&\n"
                "           moev_cores[1].processor == 1 && moev_cores[1].core == 0 &&\n"
                "           moev_regions[0].base == 0x80000000 && moev_regions[0].owner == -1 &&\n"
                "           moev_dmas[0].hart_mask == 2 && moev_dmas[0].memory_mask == 1 &&\n"
                "           l2->size[0] == 256 * 1024 && l2->size[1] == 512 * 1024 &&\n"
                "           moev_levels[l2->next].scope == MOEV_PER_SYSTEM);\n"
                "}\n",
                encoding="utf-8",
            )
            exe = Path(tmp) / "check"
            subprocess.run(
                [compiler, "-Wall", "-Wextra", "-Werror", "-o", exe, main,
                 Path(tmp) / "moev_platform.c"],
                check=True,
            )
            subprocess.run([exe], check=True)
            self.assertIn("LENGTH = 0x40000000", (Path(tmp) / "moev_memory.ld").read_text())

    def test_needs_schema_2(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(AmpError, "schema: 2"):
            write_platform_files(load_platform(PLATFORMS / "amp_2cluster.yaml"), tmp)


if __name__ == "__main__":
    unittest.main()
