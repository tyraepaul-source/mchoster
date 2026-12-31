"""How the site looks. Everything has a neutral default (static/style.css); an admin can
set an accent colour, and change any single colour for the light, dim and dark look, and turn
on funny mode (static/funny.js). That is what everybody gets who didn't choose something else
for themselves: users.look has their own "theme" and "funny", if any."""
import hashlib
import json
import re

import config as site_cfg

# variable: (label, light, dim, dark) - the same values as in style.css
COLOURS = {
    "bg": ("Page", "#ffffff", "#2c2c2c", "#0a0a0b"), "side": ("Menu", "#e0e0e0", "#1f1f1f", "#0a0a0b"),
    "raised": ("Cards and fields", "#f3f3f3", "#212121", "#0f0f11"), "hover": ("Highlight", "#cbcbcb", "#111111", "#1b1b1f"),
    "line": ("Lines", "#d7d7d7", "#4b4c55", "#27272a"), "line-strong": ("Strong lines", "#d4d4d8", "#666773", "#3f3f46"),
    "text": ("Text", "#000000", "#fafafa", "#fafafa"), "soft": ("Softer text", "#52525b", "#a1a1aa", "#a1a1aa"),
    "faint": ("Faint text", "#5c5c65", "#8b8b94", "#8b8b94"), "solid": ("Main buttons", "#18181b", "#f4f4f5", "#fafafa"),
    "ok": ("Running", "#16a34a", "#4ade80", "#22c55e"), "busy": ("In progress", "#d97706", "#fbbf24", "#f59e0b"),
    "bad": ("Problem", "#dc2626", "#f98585", "#ef4444"), "off": ("Stopped", "#a1a1aa", "#93939e", "#71717a"),
    "console": ("Console", "#0a0a0b", "#1d1e22", "#050506")}
LOOKS = ("light", "dim", "dark")
ACCENTS = (("Green", "#15803d"), ("Teal", "#0f766e"), ("Blue", "#2563eb"), ("Purple", "#7c3aed"),
           ("Pink", "#be185d"), ("Red", "#b91c1c"), ("Orange", "#c2410c"), ("Gold", "#a16207"))
# What funny mode consists of: name: (label, what happens)
FUNNY = {
    "spin": ("Spinning buttons", "The whole button turns while something loads"),
    "bars": ("Rainbow bars", "Progress bars in every color, moving"),
    "colors": ("Changing colors", "Main buttons, the logo and menu icons change color by themselves"),
    "blocks": ("Flying blocks", "Bits of block fly off the buttons you click"),
    "cheer": ("Cheering messages", "Good news falls in with confetti, bad news shakes"),
    "scared": ("Scared delete buttons", "They tremble when you point at them"),
    "animals": ("Animals", "One walks by now and then. Click it"),
    "roll": ("Barrel roll", "The page turns over when you switch the theme"),
    "windows": ("Spinning windows", "Dialogs turn while they open"),
    "wiggle": ("Wiggling", "The logo, icons, titles and checkboxes can't sit still")}
HEX = re.compile(r"#[0-9a-f]{6}")


class ThemeError(ValueError):
    pass


def _light(colour) -> float:
    def part(i):
        c = int(colour[i:i + 2], 16) / 255
        return c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4
    return .2126 * part(1) + .7152 * part(3) + .0722 * part(5)


def contrast(a, b) -> float:
    a, b = sorted((_light(a), _light(b)))
    return (b + .05) / (a + .05)


def own(user) -> dict:
    """What somebody chose for themselves: "theme", "funny", both or nothing."""
    return json.loads(user["look"] or "{}") if user else {}


def current(user=None) -> dict:
    """{"accent": "" or colour, "light": {name: colour}, "dim": {...}, "dark": {...}} - changed ones only"""
    saved = own(user).get("theme") or site_cfg.get("theme") or {}
    return {"accent": saved.get("accent", ""), **{look: saved.get(look, {}) for look in LOOKS}}


def default(name, look) -> str:
    return COLOURS[name][1 + LOOKS.index(look)]


def read(form) -> dict:
    out = {"accent": "", **{look: {} for look in LOOKS}}
    if form.get("accent_on"):
        out["accent"] = form.get("accent", "").lower()
        if not HEX.fullmatch(out["accent"]):
            raise ThemeError("Choose an accent colour.")
    for look in LOOKS:
        for name in COLOURS:
            value = form.get(f"{look}_{name}", "").lower()
            if value and not HEX.fullmatch(value):
                raise ThemeError("Colours look like #1a2b3c.")
            if value and value != default(name, look) and not (name == "solid" and value == out["accent"]):
                out[look][name] = value
        full = {name: out[look].get(name, default(name, look)) for name in COLOURS}
        for name in ("bg", "side", "raised", "hover"):       # or the way back couldn't be read either
            if contrast(full["text"], full[name]) < 3:
                raise ThemeError(f"In the {look} look, the text can't be read on “{COLOURS[name][0]}”. "
                                 "Choose colours that differ more.")
    return out


def funny(user=None) -> dict:
    """{"on": bool, "parts": the names of the effects that are chosen}"""
    saved = own(user).get("funny")
    if saved is None:
        saved = site_cfg.get("funny")
    if not isinstance(saved, dict):                      # one switch for everything, in 0.21.0
        return {"on": bool(saved), "parts": list(FUNNY)}
    return {"on": saved["on"], "parts": [p for p in FUNNY if p in saved["parts"]]}


def effects(user=None) -> str:
    chosen = funny(user)
    return " ".join(chosen["parts"]) if chosen["on"] else ""


def read_funny(form) -> dict:
    parts = [p for p in FUNNY if p in form.getlist("fun")]
    return {"on": bool(form.get("funny")) and bool(parts), "parts": parts or list(FUNNY)}


def read_own(form) -> str:
    """What the form on somebody's own page says, as stored."""
    out = {}
    if form.get("look") == "own":
        out["theme"] = read(form)
    if form.get("fun_look") == "own":
        out["funny"] = read_funny(form)
    elif form.get("fun_look") == "off":
        out["funny"] = {"on": False, "parts": list(FUNNY)}
    return json.dumps(out)


def css(theme=None) -> str:
    theme, out = theme or current(), []
    for look in LOOKS:
        where = f':root[data-theme="{look}"]' if look != "light" else ':root:not([data-theme="dim"], [data-theme="dark"])'
        rules = dict(theme.get(look) or {})
        if theme["accent"]:
            rules = {"solid": theme["accent"], **rules, "accent": theme["accent"]}
        if solid := rules.get("solid"):
            rules["on-solid"] = max("#ffffff", "#09090b", key=lambda c: contrast(c, solid))
            rules["solid-hover"] = f"color-mix(in srgb, {solid} 84%, {'#000' if look == 'light' else '#fff'})"
        if rules:
            out.append(f"{where} {{ {'; '.join(f'--{k}: {v}' for k, v in rules.items())}; }}")
    return "\n".join(out)


def version(user=None) -> str | None:
    text = css(current(user))
    return hashlib.sha256(text.encode()).hexdigest()[:12] if text else None
