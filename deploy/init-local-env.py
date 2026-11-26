#!/usr/bin/env python3
"""Create a private local Compose configuration without overwriting an existing one."""

import os
import secrets
import sys
from pathlib import Path

if len(sys.argv) > 2:
    raise SystemExit("Usage: python3 deploy/init-local-env.py [PATH]")
path = Path(sys.argv[1] if len(sys.argv) == 2 else ".env.compose.local")
if not path.name.startswith(".env.") or not path.name.endswith(".local"):
    raise SystemExit("Configuration filename must match .env.*.local; never commit it")
content = (
    f"TOMORI_LOCAL_DB_PASSWORD={secrets.token_hex(24)}\n"
    f"TOMORI_LOCAL_JWT_SECRET={secrets.token_hex(32)}\n"
    "TOMORI_LOCAL_SEED_DEMO=true\n"
    "TOMORI_LOCAL_DB_PORT=25433\n"
    "TOMORI_LOCAL_BACKEND_PORT=28141\n"
    "TOMORI_LOCAL_WEB_PORT=25173\n"
)
try:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    raise SystemExit(f"{path} already exists; left unchanged") from None
with os.fdopen(fd, "w", encoding="utf-8") as out:
    out.write(content)
print(f"Created {path}; keep it private and do not commit it.")
