"""Hoster configuration.

A hoster is a machine that actually runs Minecraft servers. It is controlled
exclusively by the mchoster site over a token-authenticated HTTP API. The
hoster never talks to end users directly; users only ever see what the site
relays (console output, file listings, lifecycle actions) and the hoster
enforces, server-side, that every file/console operation is confined to one
server's data directory.

Config file: <project>/hoster/config.json  (created by ./mchoster-hoster)
"""
import hashlib
import hmac
import json
import os
from pathlib import Path

HOSTER_DIR = Path(__file__).resolve().parent
PROJECT_DIR = HOSTER_DIR.parent
CONFIG_PATH = HOSTER_DIR / "config.json"
DATA_DIR = PROJECT_DIR / "hoster-data"          # server data dirs live here
LOG_DIR = PROJECT_DIR / "logs"

# Hard floors the hoster will never go below, no matter what config says.
# The OS and other workloads always keep at least this much headroom.
MIN_RESERVE_THREADS = 2
MIN_RESERVE_RAM_GB = 8

# Host ports handed out to Minecraft servers (mapped to 25565 inside).
MC_PORT_RANGE = (25600, 25999)

DEFAULT_PORT = 24423
DEFAULT_BACKEND = "auto"   # auto = docker


def load() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH) as fh:
        return json.load(fh)


def save(cfg: dict) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".tmp")       # it holds the token, so never leave half of it
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
        json.dump(cfg, fh, indent=2)
    os.replace(tmp, CONFIG_PATH)


def get(key, default=None):
    return load().get(key, default)


def port() -> int:
    return int(get("port", DEFAULT_PORT))


def backend() -> str:
    return str(get("backend", DEFAULT_BACKEND))


def reserve_threads() -> int:
    """Threads always kept free for the OS. Never below the hard floor."""
    try:
        return max(MIN_RESERVE_THREADS, int(get("reserve_threads", MIN_RESERVE_THREADS)))
    except (TypeError, ValueError):
        return MIN_RESERVE_THREADS


def reserve_ram_gb() -> int:
    """RAM (GiB) always kept free for the OS. Never below the hard floor."""
    try:
        return max(MIN_RESERVE_RAM_GB, int(get("reserve_ram_gb", MIN_RESERVE_RAM_GB)))
    except (TypeError, ValueError):
        return MIN_RESERVE_RAM_GB


STARTUP = ("off", "running", "all")


def startup() -> str:
    """What to start when the machine comes on, see agent.set_startup."""
    mode = get("startup", "off")
    return mode if mode in STARTUP else "off"


def data_root() -> Path:
    return Path(get("data_dir", str(DATA_DIR)))


def state_path() -> Path:
    return data_root() / ".state.json"


def instance_id() -> str:
    """Tells this hoster's containers apart from another hoster's."""
    return hashlib.sha256(str(data_root().resolve()).encode()).hexdigest()[:12]


def token_hash() -> str | None:
    return get("token_sha256")


def verify_token(presented: str | None) -> bool:
    """Constant-time-ish check of a Bearer token against the stored hash."""
    expected = token_hash()
    if not expected or not presented:
        return False
    return hmac.compare_digest(hashlib.sha256(presented.encode()).hexdigest(), expected)

