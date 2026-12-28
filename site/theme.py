"""The site's colours. Everything has a neutral default (static/style.css); an admin can
set an accent colour, and change any single colour for the light and the dark look."""
import hashlib
import re

import config as site_cfg

# variable: (label, light, dark) - the same values as in style.css
COLOURS = {
    "bg": ("Page", "#ffffff", "#0a0a0b"), "side": ("Menu", "#fafafa", "#0a0a0b"),
    "raised": ("Cards and fields", "#ffffff", "#0f0f11"), "hover": ("Highlight", "#f4f4f5", "#1b1b1f"),
    "line": ("Lines", "#e4e4e7", "#27272a"), "line-strong": ("Strong lines", "#d4d4d8", "#3f3f46"),
    "text": ("Text", "#09090b", "#fafafa"), "soft": ("Softer text", "#52525b", "#a1a1aa"),
    "faint": ("Faint text", "#71717a", "#8b8b94"), "solid": ("Main buttons", "#18181b", "#fafafa"),
    "ok": ("Running", "#16a34a", "#22c55e"), "busy": ("In progress", "#d97706", "#f59e0b"),
    "bad": ("Problem", "#dc2626", "#ef4444"), "off": ("Stopped", "#a1a1aa", "#71717a"),
    "console": ("Console", "#0a0a0b", "#050506")}
LOOKS = ("light", "dark")
ACCENTS = (("Green", "#15803d"), ("Teal", "#0f766e"), ("Blue", "#2563eb"), ("Purple", "#7c3aed"),
           ("Pink", "#be185d"), ("Red", "#b91c1c"), ("Orange", "#c2410c"), ("Gold", "#a16207"))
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


def current() -> dict:
    """{"accent": "" or colour, "light": {name: colour}, "dark": {...}} - changed ones only"""
    saved = site_cfg.get("theme") or {}
    return {"accent": saved.get("accent", ""), **{look: saved.get(look, {}) for look in LOOKS}}


def default(name, look) -> str:
    return COLOURS[name][1 + LOOKS.index(look)]


def read(form) -> dict:
    out = {"accent": "", "light": {}, "dark": {}}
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


def css(theme=None) -> str:
    theme, out = theme or current(), []
    for look, where in (("light", ':root:not([data-theme="dark"])'), ("dark", ':root[data-theme="dark"]')):
        rules = dict(theme[look])
        if theme["accent"]:
            rules = {"solid": theme["accent"], **rules, "accent": theme["accent"]}
        if solid := rules.get("solid"):
            rules["on-solid"] = max("#ffffff", "#09090b", key=lambda c: contrast(c, solid))
            rules["solid-hover"] = f"color-mix(in srgb, {solid} 84%, {'#000' if look == 'light' else '#fff'})"
        if rules:
            out.append(f"{where} {{ {'; '.join(f'--{k}: {v}' for k, v in rules.items())}; }}")
    return "\n".join(out)


def version() -> str | None:
    text = css()
    return hashlib.sha256(text.encode()).hexdigest()[:12] if text else None
