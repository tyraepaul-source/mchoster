"""Plans where customers choose the size themselves, with a slider.

`listings.sizes` is '' for a plan of one fixed size, else JSON:

  {"pick": "together", "pricing": "each", "base": 0, "per_ram": 0, "per_cpu": 0,
   "ram": [{"gb": 4, "cpu": 4, "disk": 20, "cents": 500}, ...], "cpu": []}

pick     together: one slider, and every step has its own RAM, threads and disk.
         apart: a second slider for the threads ("cpu": [{"n": 2, "cents": 0}, ...]).
pricing  rate: base + so much for each GB of RAM and each thread.
         each: every step says what it costs; with two sliders both are added up.

An order keeps the size and price it was placed with, so changing a plan never changes those.
"""
import json
import re

MANY = 64                    # steps on a slider
ALL = 2048                   # sizes with two of them
MONEY = re.compile(r"\d{1,6}([.,]\d{1,2})?")
SIZE = ("vcpus", "ram_gb", "disk_gb")
# What the form starts with
RAM = ((4, 4), (8, 4), (12, 4), (16, 6), (24, 8), (32, 8))


class SizeError(ValueError):
    pass


def of(plan) -> dict | None:
    return json.loads(plan["sizes"] or "null")


def _size(s, row, n, extra=0) -> dict:
    cost = s["base"] + row["gb"] * s["per_ram"] + n * s["per_cpu"] if s["pricing"] == "rate" else row["cents"] + extra
    return {"vcpus": n, "ram_gb": row["gb"], "disk_gb": row["disk"], "price_cents": cost}


def steps(s) -> list[list[dict]]:
    """For every step of RAM the sizes it can have: one, or one for each number of threads."""
    if s["pick"] == "together":
        return [[_size(s, row, row["cpu"])] for row in s["ram"]]
    return [[_size(s, row, c["n"], c["cents"]) for c in s["cpu"]] for row in s["ram"]]


def every(s) -> list[dict]:
    return [size for step in steps(s) for size in step]


def largest_disk(plan) -> int:
    s = of(plan)
    return max(row["disk"] for row in s["ram"]) if s else plan["disk_gb"]


def find(plan, form) -> dict | None:
    """The size that a form asks for, if this plan has it."""
    return next((size for size in every(of(plan)) if (str(size["ram_gb"]), str(size["vcpus"]))
                 == (form.get("ram_gb"), form.get("vcpus"))), None)


def words(size) -> str:
    return f"{size['ram_gb']} GB RAM, {size['vcpus']} thread{'s' if size['vcpus'] != 1 else ''}, {size['disk_gb']} GB disk"


def shown(plan, rooms) -> dict:
    """For the page. `rooms`: what is free on each hoster it may use, as (threads, RAM, disk)."""
    s = of(plan)
    table = [{"ram": step[0]["ram_gb"], "disk": step[0]["disk_gb"], "cpu": [
        [z["vcpus"], z["price_cents"], int(any(z["vcpus"] <= t and z["ram_gb"] <= r and z["disk_gb"] <= d for t, r, d in rooms))]
        for z in step]} for step in steps(s)]
    prices = [z["price_cents"] for z in every(s)]
    return {"apart": s["pick"] == "apart", "steps": table, "least": min(prices), "most": max(prices), "count": len(prices),
            "available": any(ok for step in table for _, _, ok in step["cpu"])}


# ----------------------------------------------------------- the plan's own form

def money(text, what) -> int:
    text = text.strip()
    if not MONEY.fullmatch(text):
        raise SizeError(f"Enter {what} like 5 or 4.99.")
    return round(float(text.replace(",", ".")) * 100)


def _number(text, low, high, what) -> int:
    text = text.strip()
    if not text.isascii() or not text.isdigit() or not low <= int(text[:9]) <= high:
        raise SizeError(f"{what} must be a whole number from {low} to {high}.")
    return int(text)


def read(form) -> dict:
    s = {"pick": form.get("pick"), "pricing": form.get("pricing"), "base": 0, "per_ram": 0, "per_cpu": 0, "ram": [], "cpu": []}
    if s["pick"] not in ("together", "apart") or s["pricing"] not in ("rate", "each"):
        raise SizeError("Choose how customers pick the size, and how it is priced.")
    together, each = s["pick"] == "together", s["pricing"] == "each"
    if not each:
        for key, what in (("base", "the starting price"), ("per_ram", "the price for each GB of RAM"), ("per_cpu", "the price for each thread")):
            s[key] = money(form.get(key, ""), what)
    rows = list(zip(*(form.getlist(f"step_{k}") for k in ("ram", "cpu", "disk", "price"))))
    for gb, cpu, disk, price in rows[:MANY + 1]:
        gb = _number(gb, 1, 4096, "The RAM of every step")
        s["ram"].append({"gb": gb, "cpu": _number(cpu, 1, 1024, f"The threads at {gb} GB") if together else 0,
                         "disk": _number(disk, 1, 100_000, f"The disk at {gb} GB"),
                         "cents": money(price, f"the price at {gb} GB") if each else 0})
    if not together:
        for n, price in list(zip(form.getlist("cpu_n"), form.getlist("cpu_price")))[:MANY + 1]:
            n = _number(n, 1, 1024, "The threads of every step")
            s["cpu"].append({"n": n, "cents": money(price, f"the price for {n} threads") if each else 0})
    for rows, key, what in ((s["ram"], "gb", "amount of RAM"), *([] if together else [(s["cpu"], "n", "number of threads")])):
        if not rows:
            raise SizeError(f"Add at least one {what}.")
        if len(rows) > MANY:
            raise SizeError(f"A slider can have {MANY} steps at most.")
        rows.sort(key=lambda r: r[key])
        if len({r[key] for r in rows}) < len(rows):
            raise SizeError(f"Every step needs a different {what}.")
    if len(s["ram"]) * max(1, len(s["cpu"])) > ALL:
        raise SizeError("That is too many sizes. Use fewer steps.")
    for size in every(s):
        if 0 < size["price_cents"] < 50:
            raise SizeError(f"{words(size)} would cost less than $0.50, which Stripe can't charge. Use 0 for a free size.")
        if size["price_cents"] > 99_999_999:
            raise SizeError(f"{words(size)} would cost more than Stripe can charge.")
    return s


def columns(s) -> dict:
    """The listing's own size and price, for where a plan is sorted: its cheapest."""
    first = min(every(s), key=lambda z: (z["price_cents"], z["ram_gb"], z["vcpus"]))
    return {**first, "sizes": json.dumps(s)}


def fields(plan, form) -> dict:
    """What the form shows, all as text: what was sent, what is saved, or a start."""
    plain = lambda cents: f"{cents / 100:.2f}"
    if form.get("pick"):
        rows = lambda keys, *names: [dict(zip(keys, r)) for r in zip(*(form.getlist(n) for n in names))]
        return {"sizing": form.get("sizing", "one"), "pick": form.get("pick", "together"), "pricing": form.get("pricing", "rate"),
                **{k: form.get(k, "") for k in ("base", "per_ram", "per_cpu")},
                "ram": rows(("gb", "cpu", "disk", "price"), "step_ram", "step_cpu", "step_disk", "step_price"),
                "cpu": rows(("n", "price"), "cpu_n", "cpu_price")}
    s = plan and of(plan)
    start = s or {"pick": "together", "pricing": "rate", "base": 0, "per_ram": 100, "per_cpu": 50, "ram": [], "cpu": []}
    each = start["pricing"] == "each"
    ram = start["ram"] or [{"gb": gb, "cpu": cpu, "disk": gb * 5, "cents": 0} for gb, cpu in RAM]
    cpu = start["cpu"] or [{"n": n, "cents": 0} for n in (2, 4, 6, 8)]
    return {"sizing": form.get("sizing") or ("slider" if s else "one"), "pick": start["pick"], "pricing": start["pricing"],
            **{k: plain(start[k]) for k in ("base", "per_ram", "per_cpu")},
            "ram": [{"gb": r["gb"], "cpu": r["cpu"] or max(1, r["gb"] // 4), "disk": r["disk"], "price": plain(r["cents"] if each else r["gb"] * start["per_ram"])} for r in ram],
            "cpu": [{"n": c["n"], "price": plain(c["cents"] if each else c["n"] * start["per_cpu"])} for c in cpu]}
