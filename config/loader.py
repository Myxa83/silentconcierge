# config/loader.py
from __future__ import annotations

from pathlib import Path
import os
import json
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]   # корінь проєкту
CFG = Path(__file__).resolve().parent        # папка config

CANDIDATES = [
    ROOT / ".env",
    CFG / ".env.main",
    CFG / ".env",
    CFG / ".env.local",
]

def _load_all() -> list[str]:
    loaded: list[str] = []
    for p in CANDIDATES:
        if p.exists():
            load_dotenv(p, override=True)
            loaded.append(str(p))
    return loaded

def _require(name: str) -> str:
    value = os.getenv(name)
    if value is None or not str(value).strip():
        where = ", ".join([str(p) for p in CANDIDATES if p.exists()]) or "no .env found"
        raise RuntimeError(f"Missing env var {name}. Put it into one of: {where}")
    return str(value).strip()

def _get_int(name: str, default: int = 0) -> int:
    v = os.getenv(name)
    if v is None or not str(v).strip():
        return default
    try:
        return int(str(v).strip())
    except ValueError:
        raise RuntimeError(f"{name} must be an integer")

def _get_int_list(name: str) -> list[int]:
    raw = os.getenv(name, "")
    if not raw.strip():
        return []
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError:
            raise RuntimeError(f"{name} must be a comma-separated list of integers")
    return out

# Hosting environment is authoritative for the Discord credential.
# Local dotenv files remain available as a fallback for development.
_process_discord_token = os.environ.get("DISCORD_TOKEN")
_loaded = _load_all()
if _process_discord_token is not None:
    os.environ["DISCORD_TOKEN"] = _process_discord_token

DISCORD_TOKEN = _require("DISCORD_TOKEN")
_token_source = "process environment" if _process_discord_token is not None else "dotenv"
# Accept accidental matching quotes or the HTTP Authorization scheme prefix.
_token_cleanup = False
if len(DISCORD_TOKEN) >= 2 and DISCORD_TOKEN[0] == DISCORD_TOKEN[-1] and DISCORD_TOKEN[0] in ("'", '"'):
    DISCORD_TOKEN = DISCORD_TOKEN[1:-1].strip()
    _token_cleanup = True
if DISCORD_TOKEN.lower().startswith("bot "):
    DISCORD_TOKEN = DISCORD_TOKEN[4:].strip()
    _token_cleanup = True
if not DISCORD_TOKEN:
    raise RuntimeError("DISCORD_TOKEN is empty after normalization")
# Never print any part of the credential, or its hash.
print(f"[AUTH] Discord token source={_token_source}; normalized={_token_cleanup}; "
      f"three_segments={len(DISCORD_TOKEN.split('.')) == 3}", flush=True)
del _process_discord_token
GUILD_ID = _get_int("GUILD_ID", 0)
APPLICATION_ID = os.getenv("APPLICATION_ID")
CLIENT_ID = os.getenv("CLIENT_ID")

# ---------------- JSON loader ----------------

def load_json(filename: str) -> dict:
    path = CFG / filename
    if not path.exists():
        raise FileNotFoundError(f"[config] Missing file: {path}")
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)

def load_json_optional(filename: str, default):
    path = CFG / filename
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)

# IMPORTANT: робимо optional, щоб Render не падав
STATUSES = load_json_optional("statuses.json", {"day": [], "night": []})
STATUS_PHRASES = load_json_optional("status_phrases.json", {"day_phrases": [], "night_phrases": []})
TIMEZONES = load_json_optional("timezones.json", {})

def debug_print():
    print("[env] loaded:", _loaded)
    print("[env] GUILD_ID:", GUILD_ID)
    print("[env] TOKEN: configured" if DISCORD_TOKEN else "[env] TOKEN: missing")
    print("[json] STATUSES keys:", list(STATUSES.keys()) if isinstance(STATUSES, dict) else type(STATUSES).__name__)
    print("[json] STATUS_PHRASES keys:", list(STATUS_PHRASES.keys()) if isinstance(STATUS_PHRASES, dict) else type(STATUS_PHRASES).__name__)
    print("[json] TIMEZONES type:", type(TIMEZONES).__name__)
