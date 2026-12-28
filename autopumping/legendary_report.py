"""Offline report of previously received rewards; no server or bot access.

Usage: python -m autopumping.legendary_report cases.json received_rewards.json report.json
Input is a JSON array, one entry per received reward, e.g.
[{"nickname":"Example_Player","case_id":40,"source":"awards","award_id":28}]
Use source="bonus" for bonus rewards. Do not include passwords.
"""
import argparse
import json
from pathlib import Path


CASE_IDS = {40, 42}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def build_report(catalog, received):
    index = {}
    for case in catalog["cases"]:
        if case["id"] not in CASE_IDS:
            continue
        for source in ("awards", "bonus"):
            for award in case.get(source, []):
                index[case["id"], source, award["id"]] = award
    if not isinstance(received, list):
        raise ValueError("Received rewards must be a JSON array")
    accounts = {}
    for number, row in enumerate(received, 1):
        case_id = row["case_id"]
        if case_id not in CASE_IDS:
            continue
        nickname = row["nickname"].strip()
        if not nickname:
            raise ValueError(f"Empty nickname in record {number}")
        key = case_id, row["source"], row["award_id"]
        if key not in index:
            raise ValueError(f"Unknown award in record {number}: {key}")
        award = index[key]
        if award["rarity"] != 5:
            continue
        account = accounts.setdefault(nickname.casefold(), {
            "nickname": nickname, "rewards": []
        })
        account["rewards"].append(award["name"])
    return list(accounts.values())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog")
    parser.add_argument("received")
    parser.add_argument("output")
    args = parser.parse_args()
    output = Path(args.output)
    if output.resolve() in {Path(args.catalog).resolve(), Path(args.received).resolve()}:
        parser.error("Output must differ from both input files")
    report = build_report(load_json(args.catalog), load_json(args.received))
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Accounts with legendary rewards: {len(report)}")


if __name__ == "__main__":
    main()
