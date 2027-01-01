"""Mods an admin knows to break packs. Pack fixer takes them out without trying them first."""
import config as site_cfg

DEFAULT = ["Neroland Core"]
MOST, LONGEST = 300, 100


class ListError(ValueError):
    pass


def plain(name) -> str:
    """Spaces, capitals and signs don't matter. The hoster compares the same way (packfix.plain)."""
    return "".join(c for c in str(name).casefold() if c.isalnum())


def current() -> dict:
    return {"on": True, "mods": DEFAULT, **(site_cfg.get("broken_mods") or {})}


def names() -> list:
    """What hosters are told."""
    now = current()
    return now["mods"] if now["on"] else []


def read(form) -> dict:
    mods = {}
    for line in form.get("mods", "").splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        if "://" in line:
            raise ListError(f"{line[:80]} is a link. Enter the mod's name, as a server's Mods page shows it.")
        if not plain(line) or len(line) > LONGEST:
            raise ListError(f"{line[:40]} can't be the name of a mod.")
        mods.setdefault(plain(line), line)
    if len(mods) > MOST:
        raise ListError(f"The list can have {MOST} mods at most.")
    return {"on": bool(form.get("on")), "mods": list(mods.values())}
