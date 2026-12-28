"""Compatibility entry point for the offline tutorial tests."""
from pathlib import Path
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import unittest

    suite = unittest.defaultTestLoader.discover(str(Path(__file__).resolve().parents[1] / "slava" / "tests"))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
