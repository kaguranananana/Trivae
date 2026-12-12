"""Initialize the private Compose volume before starting the existing Web CLI."""

import os
import secrets
import shutil
import sys
from pathlib import Path

os.umask(0o077)
models = Path(os.environ["TRIVAE_MODELS_CONFIG"])
if not models.exists():
    shutil.copyfile("config/models.yaml", models)
if not os.environ.get("TRIVAE_ADMIN_PASSWORD", "").strip():
    password = Path("data/admin-password")
    if not password.exists():
        with password.open("x") as stream:
            stream.write(secrets.token_urlsafe(24) + "\n")
    value = password.read_text().strip()
    if not value:
        raise RuntimeError("Empty admin-password in data volume")
    os.environ["TRIVAE_ADMIN_PASSWORD"] = value

os.execv(sys.executable, [
    sys.executable, "-m", "trivae", "web", "--no-open", "--host", "0.0.0.0",
    "--port", "8710", "--database", "data/trivae.sqlite3",
])
