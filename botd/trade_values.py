"""Trade values for the AI chat's trade checker: Adopt Me (Elvebredd + AMVGG) and Roblox limiteds (Rolimons).

The AI reads a trade screenshot, lists the items on each side and calls the check_trade tool. This module looks up
every item on the value sites, adds up both sides and gives a W / F / L verdict per site, so the numbers come from
the sites and not from the AI's memory.

No keys are needed: Rolimons has a public item API, and both Adopt Me sites put their whole value list in the
calculator page itself. Lists are kept in memory for 20 minutes.
"""

import asyncio
import difflib
import json
import logging
import re
import time

import httpx

log = logging.getLogger("botd.trade")

CACHE_SECONDS = 20 * 60
FAIR_PERCENT = 5.0  # within ±5% of each other = Fair
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/140.0 Safari/537.36"}
SOURCES = {
    "elvebredd": "https://elvebredd.com/adopt-me-calculator",
    "amvgg": "https://amvgg.com/calculator",
    "rolimons": "https://api.rolimons.com/items/v2/itemdetails",
}
_cache: dict[str, tuple[float, object]] = {}
_locks: dict[str, asyncio.Lock] = {}


# ---- loading the lists ----

def page_data(html: str) -> str:
    """The data a Next.js page sends inside self.__next_f.push([1, "..."]) script lines, joined and unescaped."""
    parts = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html):
        try:
            parts.append(json.loads(m.group(1)))
        except ValueError:
            continue
    return "".join(parts) or html


def find_list(text: str, key: str = '"pets":[') -> list:
    """The first JSON array that follows key, e.g. "pets":[{...}, ...]."""
    i = text.find(key)
    if i < 0:
        return []
    try:
        value, _ = json.JSONDecoder().raw_decode(text, i + len(key) - 1)
    except ValueError:
        return []
    return value if isinstance(value, list) else []


async def _get(source: str, loader):
    hit = _cache.get(source)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    lock = _locks.setdefault(source, asyncio.Lock())
    async with lock:
        hit = _cache.get(source)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
        async with httpx.AsyncClient(timeout=30, headers=UA, follow_redirects=True) as client:
            resp = await client.get(SOURCES[source])
            resp.raise_for_status()
        data = loader(resp)
        if not data:
            raise ValueError(f"no values found on {source}")
        _cache[source] = (time.time(), data)
        return data


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f >= 0 else None


def parse_elvebredd(html: str) -> dict[str, dict]:
    """name -> {"regular"|"neon"|"mega": {"fr", "f", "r", "np"}} from Elvebredd's calculator page."""
    out = {}
    for p in find_list(page_data(html)):
        name = str(p.get("name") or p.get(" ") or "").strip()
        if not name:
            continue
        kinds = {}
        for kind, letter in (("regular", "r"), ("neon", "n"), ("mega", "m")):
            base = _num(p.get(f"{letter}value"))
            kinds[kind] = {
                "fr": _num(p.get(f"{letter}value - fly&ride")) or base,
                "f": _num(p.get(f"{letter}value - fly")) or base,
                "r": _num(p.get(f"{letter}value - ride")) or base,
                "np": _num(p.get(f"{letter}value - nopotion")) or base,
            }
        out[name] = kinds
    return out


def parse_amvgg(html: str) -> dict[str, dict]:
    """Same shape from AMVGG. AMVGG has fly&ride and no-potion values only, so fly or ride alone uses no-potion."""
    out = {}
    for p in find_list(page_data(html)):
        name = str(p.get("name") or "").strip()
        if not name:
            continue
        kinds = {}
        for kind in ("regular", "neon", "mega"):
            fr = _num(p.get(f"{kind}Value"))
            np = _num(p.get(f"np{kind.capitalize()}Value")) or fr
            kinds[kind] = {"fr": fr, "f": np, "r": np, "np": np}
        out[name] = kinds
    return out


def parse_rolimons(data: dict) -> dict[str, dict]:
    """name -> {"value", "rap", "acronym", "demand", "projected"} from Rolimons' item API.
    Rolimons' list per item: [name, acronym, rap, value, default value, demand, trend, projected, hyped, rare, ...]."""
    demand_names = {0: "terrible", 1: "low", 2: "normal", 3: "high", 4: "amazing"}
    out = {}
    for item_id, row in (data.get("items") or {}).items():
        if not isinstance(row, list) or len(row) < 5:
            continue
        rap, value, default = _num(row[2]), _num(row[3]), _num(row[4])
        out[str(row[0])] = {"id": item_id, "acronym": str(row[1] or ""), "rap": rap or 0,
                            "value": default if default is not None else (rap or 0), "valued": value is not None,
                            "demand": demand_names.get(row[5] if len(row) > 5 else -1, "unknown"),
                            "projected": len(row) > 7 and row[7] == 1}
    return out


async def elvebredd() -> dict:
    return await _get("elvebredd", lambda r: parse_elvebredd(r.text))


async def amvgg() -> dict:
    return await _get("amvgg", lambda r: parse_amvgg(r.text))


async def rolimons() -> dict:
    return await _get("rolimons", lambda r: parse_rolimons(r.json()))


# ---- matching names ----

def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def match(name: str, catalog: dict, acronyms: bool = False) -> str | None:
    """The catalog name for what the AI read off the picture: exact, then acronym (Rolimons), then a close match."""
    if not name or not catalog:
        return None
    index = getattr(match, "_index", {})
    key = id(catalog)
    if key not in index:
        by_norm = {}
        for n in catalog:
            by_norm.setdefault(norm(n), n)
        by_acr = {}
        if acronyms:
            for n, v in catalog.items():
                if v.get("acronym"):
                    by_acr.setdefault(norm(v["acronym"]), n)
        index[key] = (by_norm, by_acr)
        match._index = index  # type: ignore[attr-defined]
    by_norm, by_acr = index[key]
    n = norm(name)
    if n in by_norm:
        return by_norm[n]
    if acronyms and n in by_acr:
        return by_acr[n]
    close = difflib.get_close_matches(n, list(by_norm), n=1, cutoff=0.82)
    return by_norm[close[0]] if close else None


def suggest(name: str, catalog: dict, limit: int = 4) -> list[str]:
    """Real names close to one the sites do not know, to help the AI correct its reading of the picture."""
    n, words = norm(name), [w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if len(w) > 2]
    by_norm = {norm(c): c for c in catalog}
    found = [by_norm[c] for c in difflib.get_close_matches(n, list(by_norm), n=limit, cutoff=0.55)]
    for c in catalog:
        if len(found) >= limit * 2:
            break
        if c not in found and any(w in c.lower() for w in words):
            found.append(c)
    return found[: limit * 2]


# ---- the check ----

ADOPT_KINDS = {"regular", "neon", "mega"}
POTIONS = {"fr", "f", "r", "np"}


def verdict(give: float, get: float) -> tuple[str, float]:
    """W / F / L for the person who sent the picture, and how much more (+) or less (-) they get, in percent."""
    if give <= 0 and get <= 0:
        return "F", 0.0
    if give <= 0:
        return "W", 100.0
    diff = (get - give) / give * 100
    if abs(diff) <= FAIR_PERCENT:
        return "F", diff
    return ("W" if diff > 0 else "L"), diff


def _int(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _fmt(v: float) -> str:
    return f"{v:,.0f}" if v >= 100 else f"{v:,.2f}".rstrip("0").rstrip(".")


def _adopt_item_value(item: dict, catalog: dict) -> tuple[str | None, float | None]:
    found = match(str(item.get("name", "")), catalog)
    if not found:
        return None, None
    kind = item.get("kind") if item.get("kind") in ADOPT_KINDS else "regular"
    potion = item.get("potion") if item.get("potion") in POTIONS else "np"
    v = (catalog[found].get(kind) or {}).get(potion)
    return found, v


def check_adopt_me(you_give: list[dict], you_get: list[dict], sites: dict[str, dict], out: list | None = None) -> str:
    lines = []
    for site, catalog in sites.items():
        lines.append(f"== {site} ({SOURCES[site]}) ==")
        totals = {}
        missing = []
        for side, items in (("You give", you_give), ("You get", you_get)):
            total = 0.0
            for it in items:
                qty = max(1, min(_int(it.get("quantity"), 1), 999))
                found, v = _adopt_item_value(it, catalog)
                label = f"{qty}x {it.get('kind', 'regular')} {it.get('potion', 'np').upper()} {it.get('name', '?')}"
                if found is None or v is None:
                    missing.append(it.get("name", "?"))
                    if out is not None and found is None:
                        out.append(("?", str(it.get("name", "?")), suggest(str(it.get("name", "")), catalog), site))
                    lines.append(f"{side}: {label} -> not found on {site}")
                    continue
                total += v * qty
                lines.append(f"{side}: {label} -> {found} = {_fmt(v)}" + (f" x{qty} = {_fmt(v * qty)}" if qty > 1 else ""))
            totals[side] = total
        word, diff = verdict(totals["You give"], totals["You get"])
        lines.append(f"Total you give: {_fmt(totals['You give'])} | total you get: {_fmt(totals['You get'])} | "
                     f"difference: {diff:+.1f}% -> {word}" + (f" (missing items: {', '.join(missing)})" if missing else ""))
        if out is not None:
            out.append((SITE_NAMES[site], totals["You give"], totals["You get"], len(missing)))
    return "\n".join(lines)


def check_limiteds(you_give: list[dict], you_get: list[dict], catalog: dict, out: list | None = None) -> str:
    lines = ["== Rolimons (https://www.rolimons.com) =="]
    totals = {}
    missing = []
    for side, items in (("You give", you_give), ("You get", you_get)):
        total = 0.0
        for it in items:
            qty = max(1, min(_int(it.get("quantity"), 1), 999))
            robux = max(0, _int(it.get("robux")))
            if robux:
                total += robux * 0.7  # Robux in a trade arrive after Roblox's 30% fee
                lines.append(f"{side}: {_fmt(robux)} Robux -> counts as {_fmt(robux * 0.7)} after the 30% fee")
                continue
            found = match(str(it.get("name", "")), catalog, acronyms=True)
            if not found:
                missing.append(it.get("name", "?"))
                if out is not None:
                    out.append(("?", str(it.get("name", "?")), suggest(str(it.get("name", "")), catalog), "rolimons"))
                lines.append(f"{side}: {it.get('name', '?')} -> not found on Rolimons")
                continue
            info = catalog[found]
            total += info["value"] * qty
            tag = "value" if info["valued"] else "no value, using RAP"
            extra = (", projected (RAP is inflated)" if info["projected"] else "") + f", demand {info['demand']}"
            lines.append(f"{side}: {qty}x {found} ({info['acronym'] or '-'}) -> {_fmt(info['value'])} ({tag}; RAP "
                         f"{_fmt(info['rap'])}{extra}) https://www.rolimons.com/item/{info['id']}")
        totals[side] = total
    word, diff = verdict(totals["You give"], totals["You get"])
    lines.append(f"Total you give: {_fmt(totals['You give'])} | total you get: {_fmt(totals['You get'])} | "
                 f"difference: {diff:+.1f}% -> {word}" + (f" (missing items: {', '.join(missing)})" if missing else ""))
    if out is not None:
        out.append(("Rolimons", totals["You give"], totals["You get"], len(missing)))
    return "\n".join(lines)


SITE_NAMES = {"elvebredd": "Elvebredd", "amvgg": "AMVGG"}


def reply_block(results: list[tuple[str, float, float]]) -> str:
    """The answer in the owner's format, one block per site:
        On Elvebredd:
        This trade is a W!
        You gave 544 and received 653!
        Profit of 109!
    """
    blocks = []
    for name, give, get in results:
        d = get - give
        money = f"Profit of {_fmt(d)}!" if d > 0 else (f"Loss of {_fmt(-d)}!" if d < 0 else "No profit or loss!")
        blocks.append(f"On {name}:\nThis trade is a {verdict(give, get)[0]}!\n"
                      f"You gave {_fmt(give)} and received {_fmt(get)}!\n{money}")
    return "\n\n".join(blocks)


async def check_trade(args: dict) -> str:
    """Runs the check_trade tool and returns plain text for the AI."""
    game = args.get("game")
    give = [i for i in (args.get("you_give") or []) if isinstance(i, dict)][:40]
    get = [i for i in (args.get("you_get") or []) if isinstance(i, dict)][:40]
    if not give and not get:
        return "No items given. List the items on each side of the trade."
    note = (f"Verdict rule: within ±{FAIR_PERCENT:g}% = F (fair), the user gets more = W (win), less = L (loss).\n")
    if game == "roblox_limiteds":
        try:
            out = []
            text = note + check_limiteds(give, get, await rolimons(), out)
            return text + _reply_note(out)
        except Exception as exc:  # noqa: BLE001 - tell the AI the site did not answer
            log.warning("Rolimons failed: %s", exc)
            return "Rolimons did not answer right now, so no values could be checked. Tell the user to try again later."
    sites, failed = {}, []
    results = await asyncio.gather(elvebredd(), amvgg(), return_exceptions=True)
    for name, res in zip(("elvebredd", "amvgg"), results):
        if isinstance(res, Exception):
            log.warning("%s failed: %s", name, res)
            failed.append(name)
        else:
            sites[name] = res
    if not sites:
        return "Neither Elvebredd nor AMVGG answered right now, so no values could be checked. Tell the user to try again later."
    out = []
    text = note + check_adopt_me(give, get, sites, out)
    text += f"\n({', '.join(SITE_NAMES[f] for f in failed)} did not answer right now.)" if failed else ""
    return text + _reply_note(out)


def _reply_note(out: list) -> str:
    """The REPLY lines for the AI, or, when an item is on none of the sites, what to fix first (never a verdict with an
    item counted as 0). A site that lacks an item another site has is left out of the reply."""
    sites = [o for o in out if o[0] != "?"]
    unknown = [o for o in out if o[0] == "?"]
    site_count = len({o[3] for o in unknown} | {o[0].lower() for o in sites})
    misses: dict[str, list] = {}
    for _, name, close, site in unknown:
        misses.setdefault(name.lower(), [name, [], set()])
        misses[name.lower()][1].extend(close)
        misses[name.lower()][2].add(site)
    nowhere = [m for m in misses.values() if len(m[2]) >= site_count]
    if nowhere:
        lines = [f"- '{m[0]}' is on none of the value sites. Closest real names: {', '.join(dict.fromkeys(m[1])) or 'none'}"
                 for m in nowhere]
        return ("\n\nNO VERDICT YET: some items are not on the value sites, probably misread from the picture:\n"
                + "\n".join(lines) + "\nLook at the picture again and call check_trade again with the real names. "
                "If you still cannot tell which item it is, ask the user, and give no verdict or numbers.")
    complete = [(name, give, get) for name, give, get, missing in sites if not missing]
    left_out = [name for name, _, _, missing in sites if missing]
    if not complete:
        return ("\n\nNO VERDICT: no site has a value for every item in this trade (for example a neon or mega version "
                "a site does not list). Tell the user which items are missing instead of giving numbers.")
    note = (f"\n(Left out {', '.join(left_out)}: it does not list every item in this trade. Say so in one short line.)"
            if left_out else "")
    return ("\n\nREPLY: start your answer with exactly these lines (translate them only if the user wrote in another "
            "language; keep the numbers):\n" + reply_block(complete) + note)


ITEM = {"type": "object", "additionalProperties": False, "required": ["name", "kind", "potion", "quantity", "robux"],
        "properties": {
            "name": {"type": "string", "description": "Adopt Me pet/item name (e.g. 'Shadow Dragon') or Roblox limited name "
                                                      "or Rolimons acronym; empty when the entry is only Robux"},
            "kind": {"type": "string", "enum": ["regular", "neon", "mega"], "description": "Adopt Me only; 'regular' otherwise"},
            "potion": {"type": "string", "enum": ["fr", "f", "r", "np"],
                       "description": "Adopt Me only: fr = fly and ride, f = fly only, r = ride only, np = no potion; "
                                      "'np' otherwise"},
            "quantity": {"type": "integer"},
            "robux": {"type": "integer", "description": "Roblox limiteds only: Robux added to this side, else 0"}}}
TOOL = {
    "name": "check_trade",
    "description": (
        "Check whether a trade is a win, fair or loss using live values from the value sites: Elvebredd and AMVGG for "
        "Adopt Me, Rolimons for Roblox limiteds. Use it whenever the user shows or describes an Adopt Me or Roblox "
        "limiteds trade. 'you_give' is what the user (the person asking) gives, 'you_get' is what they receive; in a "
        "trade screenshot the user's own offer is usually the side labelled 'You' / 'Your offer'. Read every item "
        "carefully, including neon/mega and fly/ride potions (Adopt Me shows small F / R / N / M badges) and quantities."),
    "input_schema": {"type": "object", "additionalProperties": False, "required": ["game", "you_give", "you_get"],
                     "properties": {
                         "game": {"type": "string", "enum": ["adopt_me", "roblox_limiteds"]},
                         "you_give": {"type": "array", "items": ITEM},
                         "you_get": {"type": "array", "items": ITEM}}},
    # not strict: with every server tool on, one more strict tool makes the API's compiled grammar too large (400).
    # check_trade() accepts missing or odd fields anyway.
}

PROMPT = ("\n\nTrade checker (always on): whenever a picture shows an Adopt Me or Roblox limiteds trade, call check_trade "
          "right away, even if the user did not ask anything; also when the user describes a trade in text. Never ask "
          "first and never guess values yourself. The Adopt Me trade window shows only pet pictures without names: "
          "identify each pet by its look (colour, shape, wings) from your knowledge of Adopt Me, and read its badges "
          "(N = neon, M = mega, F = fly, R = ride). 'You gave' is the user's own side (in Adopt Me the left side with "
          "their name, in Roblox 'Items you will give'). Your answer starts with the REPLY lines check_trade gives you, "
          "exactly as given, for example:\nOn Elvebredd:\nThis trade is a W!\nYou gave 544 and received 653!\nProfit of 109!\n"
          "After them add at most one short line naming the pets or items you recognised, so the user can correct you, "
          "and a short note only if an item was not found or a site did not answer. W = win, F = fair, L = lose.")
