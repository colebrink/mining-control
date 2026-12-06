import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from gpu import bus_id_for_nvsmi, normalize_pci, parse_nvidia_smi_csv  # noqa: E402
from miner import MinerError, validate_gpu_changes  # noqa: E402
from settings import SettingsError, deep_merge, validate  # noqa: E402

RANGES = {"core_offset": [-1000, 1000], "mem_offset": [-2000, 6000], "power_w": [175, 300]}

SMI_SAMPLE = """00000000:01:00.0, NVIDIA GeForce RTX 5070, 67, 75, 199.99, 200.00, 175.00, 300.00, 250.00, 2895, 13801, 100, 7042, 12227
00000000:10:00.0, NVIDIA GeForce RTX 3060, 49, 70, 99.84, 100.00, 100.00, 170.00, 170.00, 1605, 7301, 100, 1253, 12288
"""


class PciTests(unittest.TestCase):
    def test_normalise(self):
        self.assertEqual(normalize_pci("00000000:01:00.0"), "0000:01:00")
        self.assertEqual(normalize_pci("0000:10:00"), "0000:10:00")
        self.assertEqual(normalize_pci("0000:41:00"), "0000:41:00")
        self.assertEqual(normalize_pci("1:0"), "0000:01:00")
        self.assertEqual(normalize_pci("0000:0A:00"), "0000:0a:00")
        self.assertEqual(bus_id_for_nvsmi("0000:01:00"), "00000000:01:00.0")
        self.assertEqual(bus_id_for_nvsmi("0000:10:00"), "00000000:10:00.0")

    def test_parse_smi(self):
        rows = parse_nvidia_smi_csv(SMI_SAMPLE)
        self.assertEqual(len(rows), 2)
        r = rows[0]
        self.assertEqual(r["pci"], "0000:01:00")
        self.assertEqual(r["name"], "NVIDIA GeForce RTX 5070")
        self.assertEqual(r["temp_c"], 67.0)
        self.assertEqual(r["power_default_w"], 250.0)
        self.assertEqual(r["power_min_w"], 175.0)
        self.assertEqual(r["vram_total_mb"], 12227.0)
        self.assertEqual(rows[1]["power_limit_w"], 100.0)
        self.assertEqual(parse_nvidia_smi_csv("00000000:01:00.0, X, [N/A], 75, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10")[0]["temp_c"], None)


class ValidationTests(unittest.TestCase):
    def test_ok(self):
        out = validate_gpu_changes({"power_w": 200, "core_offset": 350.4, "mem_offset": 0, "enabled": True,
                                    "fan": {"mode": "fixed", "pct": 75}, "label": " 5070 "}, RANGES)
        self.assertEqual(out["core_offset"], 350)
        self.assertEqual(out["label"], "5070")
        self.assertEqual(out["fan"], {"mode": "fixed", "pct": 75})
        self.assertIsNone(validate_gpu_changes({"power_w": None}, RANGES)["power_w"])

    def test_rejects(self):
        for bad in ({"power_w": 174}, {"power_w": 301}, {"core_offset": 1001}, {"mem_offset": -2001},
                    {"fan": {"mode": "fixed", "pct": 101}}, {"fan": {"mode": "weird"}}, {"enabled": "yes"},
                    {"bogus": 1}, {"power_w": "200"}, {"fan": {"mode": "target", "min_pct": 90, "max_pct": 50}},
                    {"label": ""}):
            with self.assertRaises(MinerError, msg=str(bad)):
                validate_gpu_changes(bad, RANGES)

    def test_mem_lock(self):
        self.assertEqual(validate_gpu_changes({"mem_lock_mhz": 810}, RANGES), {"mem_lock_mhz": 810})
        self.assertEqual(validate_gpu_changes({"mem_lock_mhz": None}, RANGES), {"mem_lock_mhz": 0})
        for bad in ({"mem_lock_mhz": -1}, {"mem_lock_mhz": "810"}, {"mem_lock_mhz": True}, {"mem_lock_mhz": 50000}):
            with self.assertRaises(MinerError, msg=str(bad)):
                validate_gpu_changes(bad, RANGES)

    def test_restart_key_tolerated(self):
        self.assertEqual(validate_gpu_changes({"restart": True, "power_w": 200}, RANGES), {"power_w": 200})


class SettingsValidateTests(unittest.TestCase):
    def test_defaults_roundtrip(self):
        d = validate({})
        self.assertEqual(d["gpus"]["0000:01:00"]["power_w"], 200)
        self.assertEqual(d["gpus"]["0000:10:00"]["fan"]["min_pct"], 40)
        self.assertEqual(d["guardian"]["max_restarts_per_hour"], 4)
        self.assertIn("Balanced", d["profiles"])

    def test_partial_and_errors(self):
        d = validate({"worker": "  rig2 ", "guardian": {"stall_seconds": 60}})
        self.assertEqual(d["worker"], "rig2")
        self.assertEqual(d["guardian"]["stall_seconds"], 60)
        self.assertEqual(d["guardian"]["max_restarts_per_hour"], 4)
        with self.assertRaises(SettingsError):
            validate({"wallet": ""})
        with self.assertRaises(SettingsError):
            validate({"gpus": {"0000:01:00": {"fan": {"mode": "nope"}}}})
        with self.assertRaises(SettingsError):
            validate({"bzminer_http_port": 70000})

    def test_deep_merge(self):
        base = {"a": {"b": 1, "c": 2}, "d": 3}
        out = deep_merge(base, {"a": {"b": 9}, "e": 5})
        self.assertEqual(out, {"a": {"b": 9, "c": 2}, "d": 3, "e": 5})
        self.assertEqual(base["a"]["b"], 1)


if __name__ == "__main__":
    unittest.main()
