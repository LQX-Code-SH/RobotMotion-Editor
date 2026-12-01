"""机器人本体零点持久化测试：只写本机、按机型隔离、升级不靠前端。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'bridge' / 'dex'))

import home_pose  # noqa: E402


class HomePoseTest(unittest.TestCase):
    def test_missing_file_loads_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'none.json'
            self.assertEqual(home_pose.load(str(path)), {})

    def test_save_load_roundtrip_and_model_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'home-pose.json')
            ok, reason = home_pose.save('walker-s2', {
                'joints': {'L_hip_pitch_joint': 0.25751702, 'bad': 'x'},
                'hands': {'left': [0.1]}, 'vendor': 'pgc-gripper', 'savedAt': 123
            }, path)
            self.assertTrue(ok, reason)

            another, reason = home_pose.save('walker-tienkung-pro', {
                'joints': {'shoulder_pitch_l_joint': -0.000024}
            }, path)
            self.assertTrue(another, reason)

            data = home_pose.load(path)
            self.assertEqual(data['walker-s2']['joints'], {'L_hip_pitch_joint': 0.25751702})
            self.assertEqual(data['walker-s2']['vendor'], 'pgc-gripper')
            self.assertEqual(data['walker-s2']['savedAt'], 123)
            self.assertEqual(data['walker-tienkung-pro']['joints'],
                             {'shoulder_pitch_l_joint': -0.000024})

    def test_overwrite_replaces_same_model_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'home-pose.json')
            home_pose.save('walker-s2', {'joints': {'a': 1, 'b': 2}}, path)
            home_pose.save('other', {'joints': {'z': 9}}, path)
            home_pose.save('walker-s2', {'joints': {'a': 3}}, path)
            data = json.loads(Path(path).read_text(encoding='utf-8'))
            self.assertEqual(data['walker-s2']['joints'], {'a': 3})
            self.assertEqual(data['other']['joints'], {'z': 9})

    def test_invalid_payload_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'home-pose.json')
            for payload in ({}, {'joints': {}}, {'joints': {'a': 'nan'}}):
                ok, _ = home_pose.save('walker-s2', payload, path)
                self.assertFalse(ok)
            self.assertFalse(Path(path).exists(), 'invalid save must not create file')


if __name__ == '__main__':
    unittest.main()
