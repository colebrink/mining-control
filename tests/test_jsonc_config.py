import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from miner import fan_speed_string, generate_config, parse_jsonc, strip_jsonc  # noqa: E402
from settings import DEFAULTS, validate  # noqa: E402

REAL_CONFIG = r"C:\Mining\bzminer\bzminer_v100.16_windows\config.txt"


class JsoncTests(unittest.TestCase):
    def test_comments_and_trailing_commas(self):
        src = '''
        // leading comment
        {
          "a": "http://x//y", /* block */ "b": [1, 2, 3,],   // trailing comma in array
          "c": {"d": "// not a comment", "e": "with \\" escaped quote // still string",},
          "f": "t:70[60-100]",
        }
        '''
        d = parse_jsonc(src)
        self.assertEqual(d["a"], "http://x//y")
        self.assertEqual(d["b"], [1, 2, 3])
        self.assertEqual(d["c"]["d"], "// not a comment")
        self.assertEqual(d["c"]["e"], 'with " escaped quote // still string')
        self.assertEqual(d["f"], "t:70[60-100]")

    def test_bom_and_plain_json(self):
        self.assertEqual(parse_jsonc('\ufeff{"x": 1}'), {"x": 1})
        self.assertEqual(json.loads(strip_jsonc('{"x": [ ]}')), {"x": []})

    @unittest.skipUnless(os.path.exists(REAL_CONFIG), "real config.txt not present")
    def test_real_config_txt(self):
        with open(REAL_CONFIG, "r", encoding="utf-8", errors="replace") as f:
            d = parse_jsonc(f.read())
        self.assertIsInstance(d, dict)
        for key in ("log", "network", "safety", "pools", "devices", "device_types", "oc", "http_port"):
            self.assertIn(key, d)
        self.assertEqual(d["http_port"], 4014)
        self.assertEqual(d["pools"][0]["algo"], "pearl")
        self.assertEqual(d["devices"][0]["pci"], "0000:01:00")
        self.assertEqual(d["devices"][1]["pci"], "0000:10:00")
        self.assertEqual(d["oc"]["reset"], False)
        self.assertEqual(d["safety"]["sustain_s"], 15)


class ConfigGenTests(unittest.TestCase):
    def setUp(self):
        self.settings = validate({})
        if os.path.exists(REAL_CONFIG):
            with open(REAL_CONFIG, "r", encoding="utf-8", errors="replace") as f:
                self.template = parse_jsonc(f.read())
        else:
            self.template = {"log": {"level": "info", "file": "x"}, "safety": {"max_temp_c": 0, "resume_s": 5},
                             "pool": [], "oc": {"reset": True}}

    def test_shape(self):
        cfg = generate_config(self.template, self.settings, {"0000:01:00": "NVIDIA GeForce RTX 5070"})
        self.assertIs(cfg["http_enabled"], True)
        self.assertEqual(cfg["http_address"], "127.0.0.1")
        self.assertEqual(cfg["http_port"], 4014)
        self.assertIs(cfg["cpu_metrics"], False)
        self.assertEqual(cfg["device_types"], {"nvidia": True, "amd": False, "intel": False, "cpu": False})
        self.assertEqual(cfg["safety"]["max_temp_c"], 85)
        self.assertEqual(cfg["safety"]["sustain_s"], 15)
        self.assertEqual(cfg["safety"].get("resume_s"), 5)  # template keys preserved
        self.assertNotIn("pool", cfg)  # omitted = all pools
        pool = cfg["pools"][0]
        self.assertEqual(len(cfg["pools"]), 1)
        self.assertEqual(pool["url"], DEFAULTS["pool"]["url"])
        self.assertEqual(pool["wallet"], DEFAULTS["wallet"])
        self.assertEqual(pool["worker"], "my-rig")
        self.assertEqual(pool["pass"], "x")
        self.assertEqual(pool["algo"], "pearl")
        for k, v in (("ssl_verify", False), ("user", ""), ("devices", ""), ("cpu_threads", 0), ("cpu_affinity", ""),
                     ("proxy_port", 0)):
            self.assertEqual(pool[k], v)
        self.assertEqual(cfg["oc"], {"power_limit": "", "core_clock_offset": "", "memory_clock_offset": "",
                                     "lock_core_clock": "", "lock_memory_clock": "", "fan_speed": "", "reset": False})
        self.assertEqual(cfg["log"]["file"], "")
        devs = {d["pci"]: d for d in cfg["devices"]}
        self.assertEqual(set(devs), {"0000:01:00", "0000:10:00"})
        d = devs["0000:01:00"]
        self.assertEqual(d["name"], "NVIDIA GeForce RTX 5070")
        self.assertIs(d["enabled"], True)
        self.assertEqual(d["intensity"], 0)
        self.assertEqual(d["core_clock_offset"], "350")
        self.assertEqual(d["memory_clock_offset"], "0")
        self.assertEqual(d["power_limit"], "200")
        self.assertEqual(d["lock_core_clock"], "0")
        self.assertEqual(d["lock_memory_clock"], "")
        self.assertEqual(d["fan_speed"], "75")
        for key in ("core_clock_offset", "memory_clock_offset", "power_limit", "lock_core_clock", "lock_memory_clock",
                    "fan_speed"):
            self.assertIsInstance(d[key], str)
        self.assertEqual(devs["0000:10:00"]["core_clock_offset"], "225")
        self.assertEqual(devs["0000:10:00"]["power_limit"], "100")
        self.assertEqual(devs["0000:10:00"]["fan_speed"], "70")
        json.dumps(cfg)  # serialisable

    def test_disabled_null_power_and_fan_modes(self):
        s = self.settings
        s["gpus"]["0000:10:00"]["enabled"] = False
        s["gpus"]["0000:10:00"]["power_w"] = None
        s["gpus"]["0000:10:00"]["fan"] = {"mode": "target", "target_c": 70, "min_pct": 60, "max_pct": 100, "pct": 70}
        s["gpus"]["0000:01:00"]["fan"] = {"mode": "auto", "pct": 75, "target_c": 70, "min_pct": 60, "max_pct": 100}
        cfg = generate_config(self.template, s)
        devs = {d["pci"]: d for d in cfg["devices"]}
        self.assertIs(devs["0000:10:00"]["enabled"], False)
        self.assertEqual(devs["0000:10:00"]["power_limit"], "")
        self.assertEqual(devs["0000:10:00"]["fan_speed"], "t:70[60-100]")
        self.assertEqual(devs["0000:01:00"]["fan_speed"], "")
        self.assertEqual(fan_speed_string({"mode": "fixed", "pct": 55}), "55")


if __name__ == "__main__":
    unittest.main()
