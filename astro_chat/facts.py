"""Compact fact sheet from the engine's /v1/chart, /v1/rules and /v1/shadbala."""

from __future__ import annotations

import re

MAX_RULES = 40


def _date(iso: str | None) -> str:
    return (iso or "")[:10]


def placements(chart: dict) -> dict[str, dict]:
    return {name: {"sign": g["sign"], "sign_en": g["sign_en"], "house": g["house"]}
            for name, g in chart["grahas"].items()}


def fact_sheet(chart: dict, rules: dict, shadbala: dict) -> str:
    out: list[str] = []
    lg = chart["lagna"]
    out.append(f"Lagna: {lg['sign']} ({lg['sign_en']}) {lg['dms']}, "
               f"{lg['nakshatra']} pada {lg['nakshatra_pada']}")

    out.append("\nGrahas:")
    for name, g in chart["grahas"].items():
        d = g.get("dignity") or {}
        flags = [d.get("state") or "?"]
        if g.get("retrograde"):
            flags.append("retrograde")
        if d.get("combust"):
            flags.append("combust")
        out.append(f"- {name}: {g['sign']} ({g['sign_en']}), house {g['house']}, "
                   f"{g['dms']}, {g['nakshatra']} pada {g['nakshatra_pada']}; "
                   + ", ".join(flags))

    out.append("\nHouses:")
    for h in chart["houses"]:
        occ = ", ".join(h.get("occupants") or []) or "empty"
        out.append(f"- House {h['house']} ({h['sign']['name']}): lord {h['lord']}; {occ}")

    by_house: dict[int, list[str]] = {}
    for name, g in chart["grahas"].items():
        by_house.setdefault(g["house"], []).append(name)
    conj = [f"{' + '.join(names)} in {chart['grahas'][names[0]]['sign']} (house {h})"
            for h, names in sorted(by_house.items()) if len(names) > 1]
    out.append("\nConjunctions (same sign): " + ("; ".join(conj) or "none"))

    if chart.get("aspects"):
        out.append("\nGraha drishti (full aspects; Mars 4/8, Jupiter 5/9, Saturn 3/10, all 7):")
        for a in chart["aspects"]:
            out.append(f"- {a['graha']} (house {a['from_house']}) aspects houses "
                       + ", ".join(str(h) for h in a["aspects_houses"])
                       + "; grahas " + (", ".join(a["aspects_grahas"]) or "none"))

    nature: dict[str, list[str]] = {"benefic": [], "malefic": []}
    for name, g in chart["grahas"].items():
        kind = g.get("bphs_nature") or g.get("nature")
        if kind in nature:
            why = [r for r in g.get("bphs_nature_reasons") or [] if r != "natural classification"]
            nature[kind].append(name + (f" ({'; '.join(why)})" if why else ""))
    out.append("\nNatural benefics: " + (", ".join(nature["benefic"]) or "none"))
    out.append("Natural malefics: " + (", ".join(nature["malefic"]) or "none"))

    lords = {h["house"]: h["lord"] for h in chart["houses"]}
    fn = functional_nature(lords)
    out.append(f"Functional nature for {lg['sign']} lagna (Parashari lordship, simplified): "
               + ", ".join(f"{g} {k}" for g, k in fn.items()))

    cur = chart.get("current_dasha") or {}
    if cur.get("chain"):
        out.append(f"\nCurrent Vimshottari dasha (as of {_date(cur.get('as_of'))}):")
        for p in cur["chain"]:
            out.append(f"- {p['level']} {p['lord']}: {_date(p['start'])} to {_date(p['end'])}")

    yogas = [y for grp in (chart.get("yogas") or {}).get("yoga_details", [])
             for y in grp.get("yoga_list", []) if y.get("has_yoga")]
    out.append("\nYogas present:" if yogas else "\nYogas present: none")
    for y in yogas:
        out.append(f"- {y['name']}: {y.get('reason', '')}")

    planets = shadbala.get("planets") or {}
    if planets:
        out.append("\nShadbala (rupas, strong?, rank):")
        for name, p in planets.items():
            out.append(f"- {name}: {p['total_rupas']} rupas, "
                       f"{'strong' if p['is_strong'] else 'weak'}, rank {p['rank']}")

    fired = rules.get("rules") or []
    out.append(f"\nClassical rules that fire ({len(fired)}):")
    for r in fired[:MAX_RULES]:
        src = r.get("source") or {}
        out.append(f"- [{r['id']}] {r['meaning']} ({src.get('book', '')} "
                   f"{src.get('edition', '')} ch.{src.get('ch')} v.{src.get('v')})")
    return "\n".join(out)


def summary(chart: dict) -> str:
    lg = chart["lagna"]
    moon = chart["grahas"]["Moon"]
    chain = (chart.get("current_dasha") or {}).get("chain") or []
    dasha = "/".join(p["lord"] for p in chain)
    return (f"{lg['sign']} lagna, Moon in {moon['sign']} ({moon['nakshatra']})"
            + (f", running {dasha} dasha" if dasha else ""))


_GRAHA_LINE = re.compile(r"^- (\w+): (\w+) \((\w+)\), house (\d+),", re.M)


def parse_placements(sheet: str) -> dict[str, dict]:
    """Recover placements from a stored fact sheet, for the reply checks."""
    return {m[1]: {"sign": m[2], "sign_en": m[3], "house": int(m[4])}
            for m in _GRAHA_LINE.finditer(sheet)}


TRIKONA, KENDRA, DUSTHANA = {1, 5, 9}, {4, 7, 10}, {3, 6, 8, 11}


def functional_nature(house_lords: dict[int, str]) -> dict[str, str]:
    """Lordship-based nature (BPHS ch.34, simplified): kendra plus trikona
    lord is yogakaraka; lagna or trikona lord benefic; lord of 3/6/8/11 malefic
    unless it also owns a trikona; 2/12 and kendra-only lords neutral."""
    owned: dict[str, set[int]] = {}
    for house, lord in house_lords.items():
        owned.setdefault(lord, set()).add(int(house))
    out = {}
    for graha, houses in owned.items():
        trikona = houses & TRIKONA
        if trikona - {1} and houses & KENDRA:
            out[graha] = "yogakaraka"
        elif 1 in houses or (trikona and not houses & DUSTHANA):
            out[graha] = "benefic"
        elif houses & DUSTHANA:
            out[graha] = "mixed" if trikona else "malefic"
        else:
            out[graha] = "neutral"
    return out


_HOUSE_LINE = re.compile(r"^- House (\d+) \(\w+\): lord (\w+);", re.M)
_DASHA_LINE = re.compile(r"^- (?:maha|antar|pratyantar|sookshma|prana)\w* (\w+):", re.M)


def query_context(sheet: str) -> dict:
    """What retrieval needs from a fact sheet (fresh or stored)."""
    return {"placements": parse_placements(sheet),
            "house_lords": {int(h): lord for h, lord in _HOUSE_LINE.findall(sheet)},
            "dasha": _DASHA_LINE.findall(sheet)}
