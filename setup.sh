#!/usr/bin/env bash
# One-time local setup: creates .venv, installs dependencies, runs the tests.
set -euo pipefail
cd "$(dirname "$0")"
PY=${PYTHON:-python3}
"$PY" -c 'import sys; assert sys.version_info >= (3, 10), "Python 3.10+ required"'
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/python -m pip install --upgrade pip -q
.venv/bin/python -m pip install -r requirements.txt -q
[ -f .env ] || cp .env.example .env
.venv/bin/python -m pytest -q
echo
echo "Setup done. Start the app with:  source .venv/bin/activate && streamlit run app.py"
