"""Vercel entry point: serves the FastAPI dashboard."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dashboard.app import app  # noqa: E402,F401
