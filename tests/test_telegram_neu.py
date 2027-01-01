"""2.16: an own Telegram bot reports new models within the distance (invented data)."""

from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image
from homeassistant.config_entries import ConfigSubentryData
from homeassistant.core import HomeAssistant, SupportsResponse
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.p6_companion import telegram
from custom_components.p6_companion.const import OPT_NEU_ENTRY, OPT_NEU_KM
from tests.test_skript import _setup

CHAT = 4711


@pytest.fixture
async def aufbau(hass: HomeAssistant, monkeypatch):
    monkeypatch.setattr(telegram, "NEU_PAUSE", 0)
    entry = await _setup(hass)
    calls: list[tuple[str, dict]] = []
    fehler: list[Exception] = []

    def dienst(name):
        async def _run(call):
            if fehler:
                raise fehler[0]
            for n, m in enumerate(call.data.get("media") or [], 1):
                if any(f"/{i}?" in m["url"] for i in ns.abgelehnt):
                    raise RuntimeError(f'Failed to send message #{n} with the error message "image_process_failed"')
            calls.append((name, dict(call.data)))
            return {"chats": [{"chat_id": CHAT, "message_id": len(calls)}]} if call.return_response else None
        return _run

    for name in ("send_message", "send_photo", "send_media_group", "answer_callback_query", "edit_replymarkup"):
        hass.services.async_register("telegram_bot", name, dienst(name), supports_response=SupportsResponse.OPTIONAL)

    async def hashes():
        return None

    ns = SimpleNamespace(calls=calls, fehler=fehler, bilder={}, abgelehnt=set())

    async def image(uid, i):
        return ns.bilder.get((uid, i), (_bild(i), "image/jpeg"))

    async def bot(platform: str = "broadcast"):
        b = MockConfigEntry(domain="telegram_bot", data={"platform": platform}, subentries_data=[
            ConfigSubentryData(data={"chat_id": CHAT}, subentry_type="allowed_chat_ids", title="x", unique_id=str(CHAT))])
        b.add_to_hass(hass)
        hass.config_entries.async_update_entry(entry, options={**entry.options, OPT_NEU_ENTRY: b.entry_id, OPT_NEU_KM: 50})
        await hass.async_block_till_done()  # the options reload the integration
        ns.c = c = entry.runtime_data
        monkeypatch.setattr(c, "_hash_pictures", hashes)
        monkeypatch.setattr(c, "async_image", image)
        monkeypatch.setattr(c, "searches", lambda: {
            "nah": SimpleNamespace(data={"max_km": 50}), "weit": SimpleNamespace(data={"max_km": 75})})
        return c.neuigkeiten

    def model(uid: str, km: float | None, suche: str = "nah", bilder: int = 0, **extra):
        c = ns.c
        c.models[uid] = {
            "uid": uid, "site": "kinky", "site_id": uid, "url": f"https://www.kinky.nl/sexdate/{uid}", "name": f"Name{uid}",
            "first_seen": "2026-12-28T10:00:00+00:00", "listed": True, "searches": {suche: {"distanz": km}}, "listing": {},
            "profile": {"name": f"Name{uid}", "sedcard": {"alter": 30, "groesse": 170},
                        "vorlieben": {"Service": ["Eins", "Zwei"]},
                        "bilder": [f"https://x.invalid/{uid}/{i}.jpg" for i in range(bilder)]},
            "profile_count": 1, "next_profile_at": None, **extra}
        c._refresh_selection()

    ns.bot, ns.model = bot, model
    yield ns
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _bild(farbe: int, fmt: str = "JPEG", size: tuple[int, int] = (600, 800)) -> bytes:
    out = BytesIO()
    Image.new("RGB", size, (farbe * 9, 20, 99)).save(out, fmt)
    return out.getvalue()


async def _senden(neu, *uids):
    for u in uids:
        neu.vormerken(u)
    neu._stopp()
    await neu._senden()
    neu._stopp()


async def test_only_new_within_distance_and_silent(aufbau) -> None:
    neu = await aufbau.bot()
    assert neu.active and neu.chats == [CHAT]
    aufbau.model("A1", 49.9)
    aufbau.model("A2", 50.1, "weit")
    aufbau.model("A3", None)  # distance unknown, found by the search of 50 km
    aufbau.model("A4", None, "weit")
    aufbau.model("A5", 5, uninteressant=True)
    aufbau.model("A6", 5, listed=False)
    await _senden(neu, "A1", "A2", "A3", "A4", "A5", "A6", "GIBTESNICHT")
    assert [n for n, _ in aufbau.calls] == ["send_message"] * 2
    for _, d in aufbau.calls:
        assert d["disable_notification"] is True and d["chat_id"] == CHAT and d["config_entry_id"] == neu.entry_id
        assert "inline_keyboard" not in d  # a broadcast bot cannot answer buttons
    text = aufbau.calls[0][1]["message"]
    assert "NameA1, 30" in text and "Eins, Zwei" in text and "kinky.nl/sexdate/A1" in text
    assert neu.offen == {}
    await _senden(neu)
    assert len(aufbau.calls) == 2


async def test_maximum_age(aufbau) -> None:
    neu = await aufbau.bot()
    neu.alter = 49
    for u, alter in (("G1", 49), ("G2", 50), ("G3", None)):
        aufbau.model(u, 5)
        sed = aufbau.c.models[u]["profile"]["sedcard"]
        sed.pop("alter")
        if alter:
            sed["alter"] = alter
        aufbau.c.invalidate(u)
    await _senden(neu, "G1", "G2", "G3")
    texte = " ".join(d["message"] for _, d in aufbau.calls)
    assert "NameG1, 49" in texte and "NameG3" in texte and "NameG2" not in texte


async def test_figure_from_normal(aufbau) -> None:
    neu = await aufbau.bot()
    neu.figur = "Normal"
    cards = {"I1": {"groesse": 170, "gewicht": 50}, "I2": {"groesse": 170, "gewicht": 58, "figur": "normal"},
             "I3": {"groesse": 170, "gewicht": 66}, "I4": {"figur": "slank"}, "I5": {}, "I6": {"figur": "mollig"}}
    for u, card in cards.items():
        aufbau.model(u, 5)
        aufbau.c.models[u]["profile"]["sedcard"] = {"alter": 30, **card}
        aufbau.c.invalidate(u)
    await _senden(neu, *cards)
    texte = " ".join(d["message"] for _, d in aufbau.calls)
    assert [u for u in cards if f"Name{u}" in texte] == ["I3", "I5", "I6"]


async def test_surcharge(aufbau) -> None:
    neu = await aufbau.bot()
    neu.aufpreis = {"Service|Eins", "Service|Drei"}
    extra = {"J1": {"Service|Eins": "+50 €"}, "J2": {"Service|Zwei": "+50 €"}, "J3": {},
             "J4": {"Service|Zwei": "+10 €", "Service|Drei": "+20 €"}}
    for u, prices in extra.items():
        aufbau.model(u, 5)
        aufbau.c.models[u]["profile"]["aufpreise"] = prices
        aufbau.c.invalidate(u)
    aufbau.model("J5", 5)  # a profile stored without the field
    await _senden(neu, *extra, "J5")
    texte = " ".join(d["message"] for _, d in aufbau.calls)
    assert [u for u in (*extra, "J5") if f"Name{u}" in texte] == ["J2", "J3", "J5"]
    assert not neu.offen


async def test_taboo(aufbau) -> None:
    neu = await aufbau.bot()
    neu.aufpreis = {"Französisch|Französisch ohne"}
    taboos = {"K1": ["Kaviar", "Oral ohne Schutz"], "K2": ["Kaviar"], "K3": []}  # the texts of kaufmich
    for u, items in taboos.items():
        aufbau.model(u, 5)
        rec = aufbau.c.models[u]
        rec["site"] = "kaufmich"
        rec["profile"]["vorlieben"]["Tabus"] = items
        aufbau.c.invalidate(u)
    await _senden(neu, *taboos)
    texte = " ".join(d["message"] for _, d in aufbau.calls)
    assert [u for u in taboos if f"Name{u}" in texte] == ["K2", "K3"]


async def test_menu_moved_to_another_bot(hass: HomeAssistant, aufbau) -> None:
    neu = await aufbau.bot("polling")
    c = aufbau.c
    c.db.update(telegram_bot_menue="alt", telegram_sitzung=[[5, None]], telegram_markiert=["X"])
    entry = c.config_entry
    hass.config_entries.async_update_entry(entry, options={
        **entry.options, "telegram_config_entry": neu.entry_id, "telegram_chat_id": CHAT})
    await hass.async_block_till_done()
    c = entry.runtime_data
    assert c.db["telegram_bot_menue"] == neu.entry_id and not c.db["telegram_sitzung"] and not c.db["telegram_markiert"]
    aufbau.calls.clear()
    hass.bus.async_fire("telegram_command", {"command": "/p6", "chat_id": CHAT, "bot": {"config_entry_id": "anderer"}})
    await hass.async_block_till_done()
    assert not aufbau.calls
    hass.bus.async_fire("telegram_command", {"command": "/p6", "chat_id": CHAT, "bot": {"config_entry_id": neu.entry_id}})
    await hass.async_block_till_done()
    assert [d["config_entry_id"] for _, d in aufbau.calls] == [neu.entry_id]
    c.menue.haus.besuch = SimpleNamespace(wartet="name", gewaehlt=[], neu=0)
    hass.bus.async_fire("telegram_text", {"text": "Falsch", "chat_id": CHAT, "bot": {"config_entry_id": "anderer"}})
    await hass.async_block_till_done()
    assert c.menue.haus.besuch.gewaehlt == []


async def test_pictures_and_complete_sedcard(aufbau) -> None:
    neu = await aufbau.bot()
    aufbau.model("B1", 5, bilder=13)
    viele = [f"Angebot Nummer {i:03d}" for i in range(400)]
    aufbau.c.models["B1"]["profile"]["vorlieben"] = {"Service": viele[:200], "Bizarr": viele[200:]}
    aufbau.c.invalidate("B1")
    await _senden(neu, "B1")
    names = [n for n, _ in aufbau.calls]
    assert names[:2] == ["send_media_group"] * 2 and set(names[2:]) == {"send_message"} and len(names) > 3
    assert sum(len(d["media"]) for n, d in aufbau.calls if n == "send_media_group") == 13
    texts = [d["message"] for n, d in aufbau.calls if n == "send_message"]
    assert all(len(t) <= 4096 for t in texts)
    for v in viele:
        assert any(v in t for t in texts)
    assert all(d["disable_notification"] for _, d in aufbau.calls)


async def test_bad_pictures_do_not_cost_the_album(aufbau) -> None:
    neu = await aufbau.bot()
    aufbau.model("H1", 5, bilder=8, listing={"bild": "https://x.invalid/H1/vorschau.webp"},
                 bilder_alt=["https://x.invalid/H1/vorschau.webp"])
    b = aufbau.bilder
    b["H1", 1] = None  # gone at the site
    b["H1", 2] = (b"<html>", "image/jpeg")
    b["H1", 3] = b["H1", 0] = (_bild(0), "image/jpeg")  # the same twice
    b["H1", 7] = (_bild(7, size=(300, 280)), "image/jpeg")  # an old preview
    aufbau.abgelehnt.add(5)  # refused by Telegram
    assert len(aufbau.c.view(aufbau.c.models["H1"])["bilder"]) == 8
    await _senden(neu, "H1")
    assert [n for n, _ in aufbau.calls] == ["send_media_group"]
    media = aufbau.calls[0][1]["media"]
    assert [m["url"].split("/bild/H1/")[1].split("?")[0] for m in media] == ["0", "4", "6"]
    assert "NameH1" in media[0]["caption"] and not any("caption" in m for m in media[1:])


async def test_only_the_preview(aufbau) -> None:
    neu = await aufbau.bot()
    aufbau.model("H2", 5, listing={"bild": "https://x.invalid/H2/vorschau.webp"})
    aufbau.bilder["H2", 0] = (_bild(2, size=(300, 280)), "image/jpeg")
    await _senden(neu, "H2")
    assert [n for n, _ in aufbau.calls] == ["send_photo"] and "NameH2" in aufbau.calls[0][1]["caption"]


def test_avif_becomes_jpeg(tmp_path) -> None:
    from custom_components.p6_companion.coordinator import _read_cached, _umwandeln, _write_cached, bild_info

    assert _umwandeln(_bild(1)) is None and _umwandeln(_bild(1, "WEBP")) is None
    daten, art = _umwandeln(_bild(1, "AVIF"))
    assert art == "image/jpeg" and bild_info(daten) == ("JPEG", 600, 800)
    _write_cached(tmp_path / "a", b"alt", "image/webp")
    _write_cached(tmp_path / "a", daten, art)
    assert _read_cached(tmp_path / "a") == (daten, "image/jpeg") and len(list(tmp_path.iterdir())) == 1
    assert bild_info(b"nix") is None


async def test_known_from_another_ad(aufbau) -> None:
    neu = await aufbau.bot()
    for u in ("C1", "C2", "D1", "D2"):
        aufbau.model(u, 5)
    c = aufbau.c
    c.models["C2"]["gleich_wie"] = "C1"
    c.models["D2"]["gleich_wie"] = "D1"
    c._refresh_selection()
    await _senden(neu, "C1", "C2")  # both new: once
    assert len(aufbau.calls) == 1
    aufbau.calls.clear()
    await _senden(neu, c.models["D1"].get("dublette_von") and "D1" or "D2")  # the other one is known
    assert aufbau.calls == []


async def test_telegram_down_keeps_the_model(aufbau) -> None:
    neu = await aufbau.bot()
    aufbau.model("E1", 5)
    aufbau.fehler.append(RuntimeError("weg"))
    await _senden(neu, "E1")
    assert neu.offen == {"E1": 1}
    aufbau.fehler.clear()
    await _senden(neu)
    assert neu.offen == {} and len(aufbau.calls) == 1


async def test_buttons_of_a_receiving_bot(hass: HomeAssistant, aufbau) -> None:
    neu = await aufbau.bot("polling")
    aufbau.model("F1", 5)
    await _senden(neu, "F1")
    keys = aufbau.calls[0][1]["inline_keyboard"]
    assert keys[0][0][1] == "/nt_merken_F1"
    aufbau.calls.clear()
    data = {"id": "1", "data": "/nt_merken_F1", "chat_id": CHAT, "message": {"message_id": 5}}
    hass.bus.async_fire("telegram_callback", {**data, "bot": {"config_entry_id": "anderer"}})
    await hass.async_block_till_done()
    assert not aufbau.calls and not aufbau.c.models["F1"].get("interessant")
    hass.bus.async_fire("telegram_callback", {**data, "bot": {"config_entry_id": neu.entry_id}})
    await hass.async_block_till_done()
    assert aufbau.c.models["F1"]["interessant"] is True
    assert {d["config_entry_id"] for _, d in aufbau.calls} == {neu.entry_id}
