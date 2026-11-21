"""Operator-only: verify a new Paper ledger. No broker writes or gate changes."""

import argparse
import asyncio

from app.services.native_equity import initialize

if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("--desk", required=True, help="Previously bound dedicated desk ID")
    print(asyncio.run(initialize(args.parse_args().desk)))
