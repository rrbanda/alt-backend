"""Minimal local listener. No command routers, worker startup or desk credentials."""

from fastapi import FastAPI

from app.routers import paper_backend

app = FastAPI(title="ALT-MOM-01 Paper reads", version="0.26.0")
app.include_router(paper_backend.router, prefix="/api/v1")
