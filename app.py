"""Vercel entrypoint: Vercel's FastAPI preset loads the top-level `app` from here."""
from dashboard.app import app  # noqa: F401
