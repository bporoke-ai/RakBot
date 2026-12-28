import sys

FAILURES = []


def check(name, condition, detail=""):
    if condition:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name}  << {detail}")
        FAILURES.append(name)


def summary():
    if FAILURES:
        print(f"FAILED: {FAILURES}")
        sys.exit(1)
    print("FAILED: none — all green")
