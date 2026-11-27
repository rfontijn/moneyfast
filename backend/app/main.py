"""FastAPI entry point used by Uvicorn and Docker."""

from app.application import create_app

app = create_app()
