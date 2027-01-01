import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "utility" / "pindah" / "pindah.py"


def load_pindah_module():
    spec = importlib.util.spec_from_file_location("pindah_script", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PindahSettingsTests(unittest.TestCase):
    def test_group_limit_uses_utility_move_size_environment(self):
        pindah = load_pindah_module()
        with patch.dict(os.environ, {"UTILITY_MOVE_SIZE": "750m"}, clear=False):
            self.assertEqual(pindah.move_size_limit(), 750 * 1024 * 1024)


    def test_preserves_single_and_final_underfilled_groups(self):
        import json
        import subprocess
        import sys
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "UTILITY_MOVE_SIZE": "8000m"}
            # Single group well under the 8 GB limit (5.4 GB)
            single_input = {
                "group_1": {
                    "items": [
                        {"file": "/workspace/biasa/folder_a", "size": 2.2},
                        {"file": "/workspace/biasa/folder_b", "size": 3.2},
                    ],
                    "total_size": 5.4,
                }
            }
            (Path(tmp) / "output.json").write_text(json.dumps(single_input), encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp, env=env, check=True, capture_output=True)
            result = json.loads((Path(tmp) / "new_output.json").read_text(encoding="utf-8"))
            self.assertEqual(list(result.keys()), ["group_1"])
            self.assertEqual(len(result["group_1"]["items"]), 2)

            # Two groups where second group cannot fit into first (both > half limit)
            two_input = {
                "group_1": {
                    "items": [{"file": "/workspace/biasa/a", "size": 5.0}],
                    "total_size": 5.0,
                },
                "group_2": {
                    "items": [{"file": "/workspace/biasa/b", "size": 4.0}],
                    "total_size": 4.0,
                },
            }
            (Path(tmp) / "output.json").write_text(json.dumps(two_input), encoding="utf-8")
            subprocess.run([sys.executable, str(SCRIPT)], cwd=tmp, env=env, check=True, capture_output=True)
            result2 = json.loads((Path(tmp) / "new_output.json").read_text(encoding="utf-8"))
            self.assertEqual(list(result2.keys()), ["group_1", "group_2"])
            self.assertEqual(len(result2["group_1"]["items"]), 1)
            self.assertEqual(len(result2["group_2"]["items"]), 1)

if __name__ == "__main__":
    unittest.main()
