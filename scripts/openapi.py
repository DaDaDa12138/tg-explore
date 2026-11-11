"""Print the OpenAPI schema for the frontend type generator.

`frontend/package.json` runs this through `pnpm gen:api`; the checked-in
`frontend/openapi.json` is what `openapi-typescript` reads, so the web build does
not need a Python environment.

The environment variables are dummies: importing `app.main` builds the app object
(no lifespan, no Telegram connection), and Settings refuses to start without them.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="tgcopy-openapi-"))
os.environ.setdefault("SECRET_KEY", "openapi-export-only")
os.environ.setdefault("TELEGRAM_API_ID", "1000001")
os.environ.setdefault("TELEGRAM_API_HASH", "0123456789abcdef0123456789abcdef")

from app.main import app  # noqa: E402  (must come after the environment is set)

json.dump(app.openapi(), sys.stdout, ensure_ascii=False, indent=2)
sys.stdout.write("\n")
