"""Offline QA for the reward report; all records are synthetic, no network."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from collections import Counter
from tempfile import TemporaryDirectory
import unittest
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from autopumping.legendary_report import build_report, load_json


# Small fixture based on catalog rarity, with independent regular/bonus IDs.
CATALOG = {"cases": [
    {"id": 40, "awards": [
        {"id": 28, "rarity": 5, "name": "DODGE SRT TOMAHAWK"},
        {"id": 15, "rarity": 5, "name": "ПОДАРКИ X50000"},
        {"id": 2, "rarity": 2, "name": "Common fixture"}],
     "bonus": [{"id": 1, "rarity": 5, "name": "FORD F 650"}]},
    {"id": 42, "awards": [
        {"id": 34, "rarity": 5, "name": "25000 BC"},
        {"id": 32, "rarity": 5, "name": "PAGANI HUAYRA"},
        {"id": 2, "rarity": 2, "name": "Common fixture"}],
     "bonus": [{"id": 1, "rarity": 5, "name": "FORD F 650"}]}]}


def synthetic_records(index):
    case = 42 if index < 8 else 40
    ids = (34, 32) if case == 42 else (28, 15)
    name = f"Local_Test_{index:02}"
    return [dict(nickname=name, case_id=case, source=source, award_id=award)
            for source, award in [("awards", ids[0]), ("awards", ids[1]),
                                  ("awards", 2), ("bonus", 1)]]


class ReportQA(unittest.TestCase):
    def test_fifteen_synthetic_jobs(self):
        with ThreadPoolExecutor(max_workers=15) as pool:
            batches = list(pool.map(synthetic_records, range(15)))
        self.assertEqual(Counter(batch[0]["case_id"] for batch in batches), {42: 8, 40: 7})
        rows = [row for batch in batches for row in batch]
        report = build_report(CATALOG, rows)
        self.assertEqual(len(report), 15)
        self.assertTrue(all(len(item["rewards"]) == 3 for item in report))
        self.assertEqual(sum("25000 BC" in x["rewards"] for x in report), 8)
        self.assertEqual(sum("DODGE SRT TOMAHAWK" in x["rewards"] for x in report), 7)
        self.assertTrue(all("FORD F 650" in x["rewards"] for x in report))
        self.assertTrue(all("Common fixture" not in x["rewards"] for x in report))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "report.json"
            path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(load_json(path), report)

    def test_same_account_across_cases(self):
        a, b = synthetic_records(0), synthetic_records(8)
        for row in b:
            row["nickname"] = a[0]["nickname"].lower()
        report = build_report(CATALOG, a + b)
        self.assertEqual(len(report), 1)
        self.assertEqual(len(report[0]["rewards"]), 6)
        self.assertEqual(report[0]["rewards"].count("FORD F 650"), 2)

    def test_unknown_award_rejected(self):
        row = dict(nickname="Local_Test", case_id=42, source="awards", award_id=99999)
        with self.assertRaises(ValueError):
            build_report(CATALOG, [row])


if __name__ == "__main__":
    unittest.main()
