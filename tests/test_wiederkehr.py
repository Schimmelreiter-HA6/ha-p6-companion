"""2.15: models that come back are not new, excluded ones are not created again (invented data)."""

from datetime import timedelta
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.p6_companion.schema import ListingItem, Profile
from tests.test_skript import _setup

HAUS = "https://www.6profis.de/club/musterstadt/haus-beispiel/"
SUCHE = {"site": "6profis", "url": "https://www.6profis.de/__dein-suchergebnis.php?suche=Musterstadt", "max_km": 75}


def _item(sid: str, name: str = "Anna") -> ListingItem:
    return ListingItem(site="6profis", site_id=sid, url=f"https://www.6profis.de/x/{name.lower()}-{sid}.html",
                       name=name, ort="Musterstadt", distanz=5.0, zeitraum=None, bild=None)


class Seite:
    """Stand-in for the site."""

    def __init__(self) -> None:
        self.items: list[ListingItem] = []
        self.haus: set[str] | None = set()
        self.gone: set[str] = set()
        self.geschlecht: dict[str, str] = {}
        self.house_calls = 0

    async def listing(self, *_a):
        return list(self.items), True

    async def house_ids(self, _url):
        self.house_calls += 1
        return self.haus

    async def profile(self, url, _key=None):
        sid = url.rsplit("-", 1)[1].removesuffix(".html")
        if sid in self.gone:
            return Profile(gone=True)
        prof = Profile()
        prof.haus_url = HAUS
        if sid in self.geschlecht:
            prof.sedcard["geschlecht"] = self.geschlecht[sid]
        return prof


async def _start(hass: HomeAssistant, monkeypatch):
    entry = await _setup(hass)
    c = entry.runtime_data
    seite = c.sites["6profis"] = Seite()
    monkeypatch.setattr(c, "searches", lambda: {"s1": SimpleNamespace(data=SUCHE, title="Suche")})
    monkeypatch.setattr(c, "_kick_profiles", lambda: None)

    async def lauf(*sids: str) -> None:
        seite.items = [_item(s) for s in sids]
        await c._async_update_data()
        await c._process_profiles()
        await hass.async_block_till_done()

    return entry, c, seite, lauf


def _by_id(c, sid):
    return next((r for r in c.models.values() if r["site_id"] == sid), None)


async def _end(hass, entry):
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_house_page_keeps_model(hass: HomeAssistant, monkeypatch) -> None:
    entry, c, seite, lauf = await _start(hass, monkeypatch)
    await lauf("111", "222")
    a = _by_id(c, "111")["uid"]
    seite.haus = {"111", "222", "333"}
    await lauf("222")
    assert _by_id(c, "111")["uid"] == a and c.models[a]["listed"] and "s1" in c.models[a]["searches"]
    assert _by_id(c, "333") is None  # the house page only confirms, it adds nobody
    seite.haus = None  # not readable: nobody is removed
    await lauf("222")
    assert c.models[a]["listed"]
    seite.haus = {"222"}
    await lauf("222")
    assert a not in c.models
    calls = seite.house_calls
    await lauf("222")
    assert seite.house_calls == calls  # nobody missing: house page not loaded
    await _end(hass, entry)


async def test_back_is_not_new(hass: HomeAssistant, monkeypatch) -> None:
    entry, c, _seite, lauf = await _start(hass, monkeypatch)
    await lauf("111", "222")
    rec = _by_id(c, "111")
    uid, first = rec["uid"], rec["first_seen"]
    reg = er.async_get(hass)

    def ents():
        return {e.entity_id for e in er.async_entries_for_config_entry(reg, entry.entry_id) if f"_{uid}_" in e.unique_id}

    before = ents()
    await lauf("222")
    assert uid not in c.models and not ents()
    events = []
    hass.bus.async_listen("p6_companion_new_model", events.append)
    from custom_components.p6_companion.const import EVENT_NEW
    hass.bus.async_listen(EVENT_NEW, events.append)
    await lauf("111", "222")
    back = _by_id(c, "111")
    assert back["uid"] == uid and back["first_seen"] == first and not events
    assert c.search_state["s1"]["new"] == 0
    assert before and ents() == before  # same entities as before
    assert all(hass.states.get(e) is not None for e in before)
    # after two weeks it is new again
    await lauf("222")
    mem = c.db["gemerkt"]["6profis:111"]
    mem["weg"] = (dt_util.utcnow() - timedelta(days=15)).isoformat()
    await lauf("222")
    await lauf("111", "222")
    assert _by_id(c, "111")["uid"] != uid and len(events) == 1
    await _end(hass, entry)


async def test_reused_number_is_new(hass: HomeAssistant, monkeypatch) -> None:
    entry, c, seite, lauf = await _start(hass, monkeypatch)
    await lauf("111", "222")
    uid = _by_id(c, "111")["uid"]
    await lauf("222")
    seite.items = [_item("111", "Berta"), _item("222")]
    await c._async_update_data()
    assert _by_id(c, "111")["uid"] != uid
    await _end(hass, entry)


async def test_marked_model_linked_again(hass: HomeAssistant, monkeypatch) -> None:
    entry, c, _seite, lauf = await _start(hass, monkeypatch)
    await lauf("111", "222")
    uid = _by_id(c, "111")["uid"]
    c.models[uid]["interessant"] = True
    await lauf("222")
    assert uid in c.models and not c.models[uid]["listed"]
    c.db["gemerkt"].clear()  # unlisted by an older version
    c._remember_kept()
    n = len(c.models)
    await lauf("111", "222")
    assert len(c.models) == n and c.models[uid]["listed"] and c.models[uid]["site_id"] == "111"
    await _end(hass, entry)


async def test_excluded_and_gone_not_created_again(hass: HomeAssistant, monkeypatch) -> None:
    entry, c, seite, lauf = await _start(hass, monkeypatch)
    seite.geschlecht["111"] = "Trans"
    seite.gone.add("333")
    await lauf("111", "222", "333")
    assert _by_id(c, "111") is None and _by_id(c, "333") is None and "6profis:111" not in c.db["index"]
    nxt = c.db["next_uid"]
    await lauf("111", "222", "333")
    assert c.db["next_uid"] == nxt and len(c.models) == 1
    # an index entry left behind by an older version does not bypass the exclusion
    c.db["index"]["6profis:111"] = "M9999"
    await lauf("111", "222", "333")
    assert c.db["next_uid"] == nxt and len(c.models) == 1
    # a day later the vanished profile is tried again
    c.db["gemerkt"]["6profis:333"]["weg"] = (dt_util.utcnow() - timedelta(days=2)).isoformat()
    seite.gone.clear()
    await lauf("111", "222", "333")
    assert _by_id(c, "333")["listed"] and c.db["next_uid"] == nxt
    await _end(hass, entry)


async def test_house_ids() -> None:
    from custom_components.p6_companion.sites.sixprofis import SixProfis

    tile = ('<a href="https://www.6profis.de/x/anna-111.html" style="background-image: url(\'/a.jpg\');">'
            "<div>Anna<small>Musterstadt</small></div></a>")

    class F:
        answer = (200, tile)

        async def get_page(self, *_a):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    f = F()
    s = SixProfis(f)
    assert await s.house_ids(HAUS) == {"111"}
    f.answer = (404, "")
    assert await s.house_ids(HAUS) == set()
    f.answer = (503, "")
    assert await s.house_ids(HAUS) is None
    f.answer = TimeoutError()
    assert await s.house_ids(HAUS) is None
