"""Passive map-object capture for an explicitly authorised test endpoint."""
import hashlib
import json
import math
import sqlite3
import threading
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
import os

def configured_endpoint():
    return os.environ.get("BOT_MAP_CAPTURE_ENDPOINT", "").strip()

def database_path(root, endpoint):
    return Path(root).resolve() / "map_capture" / (hashlib.sha256(endpoint.encode()).hexdigest() + ".sqlite3")

def map_record(result):
    if not isinstance(result, dict) or result.get("type") != "rpc":
        return None
    rid = result.get("rpc_id")
    if rid not in (377, 432):
        return None
    p = result.get("parsed_payload")
    if not isinstance(p, dict):
        return None
    try:
        xyz = [float(p[k]) for k in ("x", "y", "z")]
        if not all(math.isfinite(v) for v in xyz):
            return None
        if rid == 432:
            if p.get("attached_player_id") != 65535 or p.get("attached_vehicle_id") != 65535:
                return None
            if not isinstance(p.get("text"), str):
                return None
            kind = "labels"
            record = {"id": int(p["label_id"]), "position": xyz, "text": p["text"],
                      "color": int(p["color"])}
        else:
            kind = "pickups"
            record = {"id": int(p["pickup_id"]), "position": xyz,
                      "model_id": int(p["model_id"]), "spawn_type": int(p["spawn_type"])}
        key = json.dumps({k: v for k, v in record.items() if k != "id"},
                         ensure_ascii=False, sort_keys=True, allow_nan=False)
        return kind, key, json.dumps(record, ensure_ascii=False, allow_nan=False)
    except (KeyError, ValueError, TypeError, OverflowError):
        return None

class MapCapture:
    def __init__(self, root, endpoint):
        path = database_path(root, endpoint)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, timeout=1.0, check_same_thread=False)
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS objects (kind TEXT, fingerprint TEXT, record TEXT, PRIMARY KEY(kind, fingerprint))")
            self.db.commit()
        except Exception:
            self.db.close()
            raise

    def observe(self, result):
        row = map_record(result)
        if row is not None:
            with self.lock, self.db:
                self.db.execute("INSERT OR IGNORE INTO objects VALUES (?, ?, ?)", row)

    def close(self):
        with self.lock:
            self.db.close()

def export_map(root, endpoint, output):
    path = database_path(root, endpoint)
    if not path.is_file():
        return None
    counts = {}
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        db.execute("BEGIN")
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
            for kind in ("labels", "pickups"):
                count = 0
                with archive.open(kind + ".json", "w") as out:
                    out.write(b"[\n")
                    for (record,) in db.execute("SELECT record FROM objects WHERE kind = ? ORDER BY fingerprint", (kind,)):
                        if count:
                            out.write(b",\n")
                        out.write(record.encode("utf-8"))
                        count += 1
                    out.write(b"\n]\n")
                counts[kind] = count
            archive.writestr("metadata.json", json.dumps({
                "endpoint": endpoint, "counts": counts, "coverage": "observed_stream_only",
                "pickup_classification": "raw_model_and_type",
                "coordinate_order": ["x", "y", "z"]
            }, ensure_ascii=False, indent=2))
        return counts
    finally:
        db.close()
