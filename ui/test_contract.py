#!/usr/bin/env python3
"""The panel repeats a few of the fan service's values (rogcore cannot import a root-owned program
at every start just to read them). This test loads service/rog_fand.py by path, as rogcore loads
rog_sensors, and fails when the two drift apart. It only imports and calls validators: no sensor,
fan or file outside the repository is touched."""
import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rogcore as core  # noqa: E402

SERVICE = Path(core.ROOT) / "service"


def load(name):
    spec = importlib.util.spec_from_file_location(name, SERVICE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)        # rog_fand imports its neighbours by name
    spec.loader.exec_module(module)
    return module


sys.path.insert(0, str(SERVICE))
fand = load("rog_fand")


class ContractTest(unittest.TestCase):
    def test_modes_profiles_fans_and_presets(self):
        self.assertEqual(set(core.FAND_MODES), set(fand.MODES))
        self.assertEqual(tuple(core.PROFILES), tuple(fand.CONTROL_PROFILES))
        self.assertEqual(tuple(core.FANS), tuple(fand.FANS))
        self.assertEqual(tuple(core.AUTOTUNE_PRESETS), tuple(fand.MODEL_PRESETS))
        self.assertEqual({m for m in core.FAND_MODES if m.startswith("preset:")},
                         {"preset:" + name for name in fand.PRESETS})

    def test_board_temperature_sensors(self):
        self.assertEqual(tuple(core.BOARD_TEMPS), tuple(fand.BOARD_TEMPS))
        self.assertEqual(tuple(core.BOARD_TEMPS), tuple(core.sensor_module().BOARD_TEMPS))

    def test_status_version_and_learned_level(self):
        self.assertEqual(fand.VERSION, 1)       # the only version validate_fand_sample accepts
        self.assertEqual(core.MAX_LEVEL, fand.MAX_LEVEL)

    def test_table_limits_for_reading(self):
        """Whatever table the service accepts, the panel must read; the panel's own row limit
        applies only to tables it writes."""
        top = [dict(min_gpu_w=0, floors=[0, 0, 0]), dict(min_gpu_w=core.TABLE_MAX_W, floors=[100, 100, 100])]
        fand.validate_table(top)
        self.assertEqual(len(core.table_rows(top)), 2)
        over = [top[0], dict(min_gpu_w=core.TABLE_MAX_W + 1, floors=[0, 0, 0])]
        for check in (fand.validate_table, core.table_rows):
            with self.assertRaises(ValueError):
                check(over)
        long = [dict(min_gpu_w=i, floors=[0, 0, 0]) for i in range(core.MAX_TABLE_ROWS + 4)]
        fand.validate_table(long)
        self.assertEqual(len(core.table_rows(long)), len(long))
        with self.assertRaises(ValueError):
            core.check_model(long)
        for bad in ([], [dict(min_gpu_w=5, floors=[0, 0, 0])], [dict(min_gpu_w=0, floors=[0, 0, 101])]):
            for check in (fand.validate_table, core.table_rows):
                with self.assertRaises((ValueError, KeyError, TypeError)):
                    check(bad)

    def config_accepts(self, **changes):
        cfg = dict(json.loads((SERVICE / "config.example.json").read_text()), **changes)
        with patch.object(fand, "read_json", return_value=cfg):
            try:
                fand.config()
                return True
            except ValueError:
                return False

    def test_band_edge_limits_for_reading(self):
        keys = {"gpu_w": "learn_gpu_bands_w", "board_c": "learn_board_bands_c"}
        self.assertTrue(self.config_accepts())
        for name, (low, high) in core.EDGE_LIMITS.items():
            self.assertTrue(self.config_accepts(**{keys[name]: [low, high]}), name)
            self.assertFalse(self.config_accepts(**{keys[name]: [low, high + 1]}), name)
            self.assertFalse(self.config_accepts(**{keys[name]: [low - 1, high]}), name)
        most = list(range(1, core.MAX_EDGES + 1))
        fand.band_edges(most, 1, 1000)
        with self.assertRaises(ValueError):
            fand.band_edges(most + [core.MAX_EDGES + 1], 1, 1000)

    def test_the_shipped_table_and_config_read_in_the_panel(self):
        cfg = json.loads((SERVICE / "config.example.json").read_text())
        self.assertEqual(core.table_rows(cfg["table"]), [dict(r, floors=list(r["floors"])) for r in cfg["table"]])
        for name, key in (("gpu_w", "learn_gpu_bands_w"), ("board_c", "learn_board_bands_c")):
            low, high = core.EDGE_LIMITS[name]
            self.assertTrue(all(low <= v <= high for v in cfg[key]) and len(cfg[key]) <= core.MAX_EDGES)


if __name__ == "__main__":
    unittest.main()
