"""No entitled market-data adapter or timestamped regime observations are registered."""

from fastapi import HTTPException


def unavailable(dataset: str) -> HTTPException:
    return HTTPException(
        503,
        {
            "error": "MARKET_DATA_UNAVAILABLE",
            "message": f"No qualified source of {dataset} observations is configured.",
        },
    )
