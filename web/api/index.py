"""Vercel entrypoint: bundles the whole web/ dir (see vercel.json includeFiles)
and exposes the Flask WSGI app for @vercel/python to serve."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import app  # noqa: E402  (Flask's WSGI app, picked up by @vercel/python)
