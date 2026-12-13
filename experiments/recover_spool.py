"""Recover an owned run after independently confirming all its processes stopped."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobs.spool import Spool


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("run")
    parser.add_argument("--confirmed-no-processes", action="store_true", required=True)
    args = parser.parse_args()
    spool = Spool(args.root)
    try:
        spool.acquire()
        spool.recover_confirmed_stopped(args.run)
    except (OSError, ValueError) as error:
        print(f"Recovery refused ({type(error).__name__}).")
        return 1
    finally:
        spool.release()
    print("Owned run removed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
