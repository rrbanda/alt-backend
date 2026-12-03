"""Native and container entry point: python -m app."""
import uvicorn

from app.config import settings


def main() -> None:
    uvicorn.run(
        "app.main:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        workers=settings.API_WORKERS,
        log_level=settings.API_LOG_LEVEL,
        access_log=True,   # log every HTTP request with method, path, status, timing
    )


if __name__ == "__main__":
    main()
