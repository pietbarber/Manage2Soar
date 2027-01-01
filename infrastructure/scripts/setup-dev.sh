#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."

if ! command -v uv >/dev/null 2>&1; then
    echo "Install uv from https://docs.astral.sh/uv/getting-started/installation/ and rerun this script." >&2
    exit 1
fi

uv sync
uv run pre-commit install

cat <<'NEXT'

Configure .env using .env.example and create the local PostgreSQL database and
user as described in README.md. Then run these commands from the repository root:

  npm ci && npm run vendor
  uv run python manage.py migrate
  uv run python manage.py createsuperuser
  uv run python manage.py runserver 127.0.0.1:8001

Open http://127.0.0.1:8001 to use Manage2Soar.
NEXT
