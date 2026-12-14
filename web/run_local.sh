#!/bin/sh
cd "$(dirname "$0")"
export APP_MODE=local
export ANTHROPIC_API_KEY=sk-local-preview
export PORT=5050
if [ ! -d .venv ]; then python3 -m venv .venv; .venv/bin/pip install -q flask flask-limiter redis anthropic psycopg psycopg-binary dodopayments; fi
exec .venv/bin/python app.py
