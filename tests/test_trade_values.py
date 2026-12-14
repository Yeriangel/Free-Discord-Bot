"""Trade checker and pictures in the AI chat: parsing the value sites, W/F/L, and the picture message format.

No network: the value lists are small samples shaped like the real pages.
"""
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from botd import trade_values as tv
from botd.modules import ai_providers
from botd.modules.claude_chat import LOOKUP_NAMES, history_text, picture_blocks


def _next_page(payload: str) -> str:
    """A page shaped like a Next.js page: the data inside self.__next_f.push([1, "..."]) lines, split in two."""
    half = len(payload) // 2
    return "".join(f'<script>self.__next_f.push([1,{json.dumps(part)}])</script>' for part in (payload[:half], payload[half:]))


ELVE = _next_page('38:["$","$L50",null,{"catalog":{"version":1,"pets":[' + json.dumps({
    " ": "Shadow Dragon", "name": "Shadow Dragon", "rvalue": 692, "nvalue": 1365, "mvalue": 3320,
    "rvalue - fly&ride": 692, "rvalue - fly": 695, "rvalue - ride": 698, "rvalue - nopotion": 865,
    "nvalue - fly&ride": 1365, "nvalue - nopotion": 1979, "mvalue - fly&ride": 3320, "mvalue - nopotion": 5312}) + ']}}]')
AMV = _next_page('{"pets":[' + json.dumps({
    "name": "Shadow Dragon", "regularValue": "3.87", "npRegularValue": "4.6", "neonValue": "7.6",
    "npNeonValue": "10.55", "megaValue": "18.425", "npMegaValue": "31.1"}) + ',' + json.dumps({
    "name": "Bat Dragon", "regularValue": "5.66", "neonValue": "11"}) + ']}')
ROLI = {"success": True, "items": {
    "1365767": ["Valkyrie Helm", "Valk", 281704, 290000, 290000, 4, 2, -1, -1, -1, 1],
    "1028606": ["Red Baseball Cap", "", 1501, -1, 1501, -1, -1, -1, -1, -1, 1],
    "999": ["Hyped Hat", "HH", 50000, -1, 50000, 2, 2, 1, -1, -1, 1]}}


def test_parse_sites():
    e = tv.parse_elvebredd(ELVE)["Shadow Dragon"]
    assert e["neon"]["fr"] == 1365 and e["regular"]["np"] == 865 and e["regular"]["f"] == 695
    assert e["mega"]["f"] == 3320  # missing fly value falls back to the base value
    a = tv.parse_amvgg(AMV)
    assert a["Shadow Dragon"]["neon"]["fr"] == 7.6 and a["Shadow Dragon"]["neon"]["f"] == 10.55  # fly alone = no-potion
    assert a["Bat Dragon"]["regular"]["np"] == 5.66  # no np value -> the FR value
    r = tv.parse_rolimons(ROLI)
    assert r["Valkyrie Helm"]["value"] == 290000 and r["Valkyrie Helm"]["valued"]
    assert r["Red Baseball Cap"]["value"] == 1501 and not r["Red Baseball Cap"]["valued"]  # RAP when no value
    assert r["Hyped Hat"]["projected"]


def test_name_matching():
    r = tv.parse_rolimons(ROLI)
    assert tv.match("valk", r, acronyms=True) == "Valkyrie Helm"
    assert tv.match("valkyrie helm", r) == "Valkyrie Helm"
    assert tv.match("Valkyre Helm", r) == "Valkyrie Helm"  # a typo from reading the picture
    assert tv.match("Something Else", r) is None
    a = tv.parse_amvgg(AMV)
    assert tv.match("bat dragn", a) == "Bat Dragon"


def test_verdict():
    assert tv.verdict(100, 103)[0] == "F"
    assert tv.verdict(100, 96)[0] == "F"
    assert tv.verdict(100, 120) == ("W", 20.0)
    assert tv.verdict(100, 50) == ("L", -50.0)
    assert tv.verdict(0, 10)[0] == "W" and tv.verdict(0, 0)[0] == "F"


def test_check_adopt_me_and_limiteds():
    sites = {"elvebredd": tv.parse_elvebredd(ELVE), "amvgg": tv.parse_amvgg(AMV)}
    item = {"name": "shadow dragon", "kind": "neon", "potion": "fr", "quantity": 1, "robux": 0}
    text = tv.check_adopt_me([item], [{**item, "kind": "mega"}], sites)
    assert "== elvebredd" in text and "== amvgg" in text and text.count("-> W") == 2
    text = tv.check_adopt_me([item], [{**item, "name": "Unknown Pet"}], sites)
    assert "not found on elvebredd" in text and "missing items: Unknown Pet" in text and "-> L" in text

    roli = tv.parse_rolimons(ROLI)
    give = [{"name": "Valk", "kind": "regular", "potion": "np", "quantity": 1, "robux": 0}]
    get = [{"name": "Red Baseball Cap", "kind": "regular", "potion": "np", "quantity": 2, "robux": 0},
           {"name": "", "kind": "regular", "potion": "np", "quantity": 1, "robux": 1000}]
    text = tv.check_limiteds(give, get, roli)
    assert "290,000" in text and "no value, using RAP" in text and "counts as 700" in text and "-> L" in text


def test_reply_block():
    assert tv.reply_block([("Rolimons", 544, 653)]) == \
        "On Rolimons:\nThis trade is a W!\nYou gave 544 and received 653!\nProfit of 109!"
    assert tv.reply_block([("Rolimons", 653, 544)]).endswith("Loss of 109!")
    two = tv.reply_block([("Elvebredd", 544, 653), ("AMVGG", 550, 570)])
    assert two == ("On Elvebredd:\nThis trade is a W!\nYou gave 544 and received 653!\nProfit of 109!\n\n"
                   "On AMVGG:\nThis trade is a F!\nYou gave 550 and received 570!\nProfit of 20!")
    assert tv.reply_block([]) == ""


def test_unknown_items_block_the_verdict():
    sites = {"elvebredd": tv.parse_elvebredd(ELVE), "amvgg": tv.parse_amvgg(AMV)}
    sd = {"name": "Shadow Dragon", "kind": "mega", "potion": "fr", "quantity": 1, "robux": 0}
    out = []
    tv.check_adopt_me([{**sd, "name": "Snow Pegasus", "kind": "regular"}], [sd], sites, out)
    note = tv._reply_note(out)
    assert "NO VERDICT YET" in note and "Snow Pegasus" in note and "This trade is" not in note
    # an item only one site lists: that site answers, the other is left out
    out = []
    tv.check_adopt_me([{**sd, "name": "Bat Dragon", "kind": "regular", "potion": "np"}], [sd], sites, out)
    note = tv._reply_note(out)
    assert "On AMVGG:" in note and "On Elvebredd:" not in note and "Left out Elvebredd" in note


def test_check_trade_when_sites_fail(monkeypatch):
    async def boom():
        raise RuntimeError("down")

    monkeypatch.setattr(tv, "elvebredd", boom)
    monkeypatch.setattr(tv, "amvgg", boom)
    monkeypatch.setattr(tv, "rolimons", boom)
    item = {"name": "x", "kind": "regular", "potion": "np", "quantity": 1, "robux": 0}
    assert "Neither Elvebredd nor AMVGG" in asyncio.run(tv.check_trade({"game": "adopt_me", "you_give": [item], "you_get": []}))
    assert "Rolimons did not answer" in asyncio.run(tv.check_trade({"game": "roblox_limiteds", "you_give": [item], "you_get": []}))
    assert "No items" in asyncio.run(tv.check_trade({"game": "adopt_me", "you_give": [], "you_get": []}))


def test_tool_is_a_lookup():
    assert tv.TOOL["name"] in LOOKUP_NAMES
    schema = tv.TOOL["input_schema"]["properties"]["you_give"]["items"]
    assert set(schema["required"]) == set(schema["properties"])
    # with every server tool on, one more strict tool made the API's grammar too large (400 in v1.0.26)
    assert not tv.TOOL.get("strict")
    odd = {"name": "Valk", "quantity": "two", "robux": None}
    assert "Valkyrie Helm" in tv.check_limiteds([odd], [{"name": "", "robux": "500"}], tv.parse_rolimons(ROLI))


def test_pictures_in_messages():
    assert picture_blocks([], "hi") == "hi"
    blocks = picture_blocks([("image/png", b"\x89PNG")], "is this a W?")
    assert blocks[0]["type"] == "image" and blocks[0]["source"]["media_type"] == "image/png"
    assert blocks[-1] == {"type": "text", "text": "is this a W?"}
    assert history_text("hi", 2) == "hi\n[sent 2 pictures]" and history_text("hi", 0) == "hi"
    out = ai_providers.to_openai_messages("sys", [{"role": "user", "content": blocks}])
    parts = out[1]["content"]
    assert parts[0]["type"] == "image_url" and parts[0]["image_url"]["url"].startswith("data:image/png;base64,")
    assert parts[1] == {"type": "text", "text": "is this a W?"}


def test_picture_type_comes_from_the_bytes():
    """v1.0.27: Discord labelled a PNG screenshot as WebP and Claude refused it (400)."""
    import asyncio
    from types import SimpleNamespace

    from botd.modules import claude_chat as cc

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    assert cc.image_type(png) == "image/png"
    assert cc.image_type(b"\xff\xd8\xff\xe0abc") == "image/jpeg"
    assert cc.image_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert cc.image_type(b"hello") is None

    async def read():
        return png

    att = SimpleNamespace(content_type="image/webp", size=len(png), width=800, height=400, read=read, proxy_url="")
    out, skipped = asyncio.run(cc.ClaudeChat._download([att]))
    assert out == [("image/png", png)] and skipped == 0
