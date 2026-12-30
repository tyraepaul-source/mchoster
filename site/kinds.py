"""The kinds of server somebody can choose, as on the cards of _type_picker.html.

A plan can offer some of them (listings.kinds), and an account or group can be kept to
some of them ("kinds" in its limits). None means all, also ones that come later.
"""
import json

KINDS = {"paper": "Optimized vanilla", "folia": "Many players", "vanilla": "Pure vanilla", "modded": "Modded",
         "modpack": "Modpack", "bedrock": "Bedrock", "import": "Import"}
SHORT = {"paper": "Paper", "folia": "Folia", "vanilla": "Vanilla", "modded": "mods", "modpack": "modpacks", "bedrock": "Bedrock",
         "import": "your own server as a .zip"}
FIXABLE = ("paper", "folia", "vanilla", "modded", "modpack")       # a plan can say exactly which version


def clean(names) -> list[str] | None:
    """What was ticked, in order. None if it is everything."""
    out = [k for k in KINDS if k in names]
    return None if len(out) == len(KINDS) else out


def of_plan(plan) -> list[str] | None:
    """What customers can choose from in a plan that leaves it to them."""
    return json.loads(plan["kinds"]) if plan["kinds"] else None


def both(a, b) -> list[str] | None:
    return b if a is None else a if b is None else [k for k in a if k in b]


def of_server(row) -> str:
    return "modded" if row["preset"] in ("fabric", "forge", "neoforge") else row["preset"]


def problem(allowed, kind, runs=None) -> str | None:
    """Why this kind can't be chosen, if so. `runs`: for an import, what is in it. Import is a way
    around the others otherwise, so where others are offered too, it is only for those."""
    if allowed is None:
        return None
    if kind not in allowed:
        return f"{KINDS.get(kind, 'This kind of server')} isn't available here. Choose one of the others."
    if kind == "import" and runs and allowed != ["import"]:
        kinds = {"modded", "modpack"} if runs in ("fabric", "forge", "neoforge") else {runs}
        if not kinds & set(allowed):
            return f"The server in this file runs {runs.capitalize()}, which isn't available here."
    return None


def words(allowed) -> str:
    """For customers, such as: Vanilla, Paper or mods"""
    names = [SHORT[k] for k in (["vanilla", "paper", "modded", "modpack", "bedrock"] if allowed is None else allowed)]
    text = " or ".join(filter(None, [", ".join(names[:-1]), names[-1]]))
    return text[:1].upper() + text[1:]
