"""Load the campus portal profile.

Institution-specific details (hosts, app ids, form field names, business
endpoint paths, response keys) live in portal/site.local.yaml, which is
git-ignored. The bundled site.example.yaml contains placeholders so tests
and demos run without exposing a real campus service.
"""

import os
from pathlib import Path

import yaml

_DIR = Path(__file__).resolve().parent
EXAMPLE = _DIR / "site.example.yaml"
LOCAL = _DIR / "site.local.yaml"
ENV_FILE = "PORTAL_SITE_FILE"


def load_site(cfg: dict | None = None) -> dict:
    override = (cfg or {}).get("portal", {}).get("site")
    if override:
        return override
    path = os.environ.get(ENV_FILE)
    if path:
        return _read(Path(path))
    return _read(LOCAL if LOCAL.exists() else EXAMPLE)


def _read(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)
