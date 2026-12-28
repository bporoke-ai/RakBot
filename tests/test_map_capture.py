import json
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from map_capture import MapCapture, export_map, map_record

class MapCaptureTests(unittest.TestCase):
    def test_dedup_and_export(self):
        p = {"pickup_id": 1, "model_id": 1273, "spawn_type": 1, "x": 1, "y": 2, "z": 3}
        packet = {"type": "rpc", "rpc_id": 377, "parsed_payload": p}
        label = {"label_id": 2, "color": 255, "x": 1, "y": 2, "z": 3, "text": "Дом",
                 "attached_player_id": 65535, "attached_vehicle_id": 65535}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            capture = MapCapture(root, "127.0.0.1:7777")
            try:
                capture.observe(packet)
                capture.observe(packet)
                p["pickup_id"] = 5
                capture.observe(packet)
                p["x"] = 10
                capture.observe(packet)
                capture.observe({"type": "rpc", "rpc_id": 432, "parsed_payload": label})
            finally:
                capture.close()
            output = root / "map.zip"
            self.assertEqual(export_map(root, "127.0.0.1:7777", output), {"labels": 1, "pickups": 2})
            with ZipFile(output) as archive:
                self.assertEqual(json.loads(archive.read("labels.json"))[0]["text"], "Дом")
                self.assertEqual(len(json.loads(archive.read("pickups.json"))), 2)

    def test_excludes_attached_and_unrelated(self):
        self.assertIsNone(map_record({"type": "rpc", "rpc_id": 432, "parsed_payload": {
            "x": 0, "y": 0, "z": 0, "attached_player_id": 1, "attached_vehicle_id": 65535}}))
        self.assertIsNone(map_record({"type": "rpc", "rpc_id": 414, "parsed_payload": {}}))
