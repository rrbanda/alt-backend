"""Capture the dated original's close check on a separately provisioned receipt login."""

import argparse
import asyncio

from app.services.mechanical_receipts import capture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("original", help="exact immutable original ticket digest")
    args = parser.parse_args()
    # The reference identifies a result (including BLOCKED); it is not an approval.
    print(asyncio.run(capture(args.original, "CLOSE")))


if __name__ == "__main__":
    main()
