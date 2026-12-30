"""Strict demo test runner: a missing prerequisite must fail CI, not skip it."""
from pathlib import Path
import unittest


def main():
    root = Path(__file__).resolve().parents[1]
    suite = unittest.defaultTestLoader.discover(str(root / 'tests'), top_level_dir=str(root))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.skipped:
        print(f'ERROR: {len(result.skipped)} skipped demo tests are not allowed in CI.')
    return 0 if result.testsRun and result.wasSuccessful() and not result.skipped else 1


if __name__ == '__main__':
    raise SystemExit(main())
