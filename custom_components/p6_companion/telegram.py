"""Telegram menu (/p6 or the command of texte.yaml): suggestions, wish list and visited models, each with all photos and the sedcard."""

from __future__ import annotations

import asyncio
import copy
import logging
import re
from html import escape, unescape
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

from . import ranking
from .const import (
    CONF_MAX_KM,
    DEFAULT_MAX_KM,
    OPT_NEU_ALTER,
    OPT_NEU_AUFPREIS,
    OPT_NEU_ENTRY,
    OPT_NEU_FIGUR,
    OPT_NEU_KM,
    OPT_TG_CHAT,
    OPT_TG_ENTRY,
)
from .coordinator import bild_info
from .figur import LEVELS
from .haus import P as HAUS, HausDialog
from .render import SITE_NAMES, display_vorlieben, km_text, kontakt_text, tabu_kat, u_html, visible_sedcard

if TYPE_CHECKING:
    from .coordinator import P6CompanionCoordinator

_LOGGER = logging.getLogger(__name__)

TG = "telegram_bot"
PREFIX = "/nt_"
LIMIT = 10  # models per list
ALBUM = 10  # photos per media group (Telegram limit)
PAUSE = 2.0  # seconds between two models, against the flood limit
TEXT_MAX = 4000  # Telegram allows 4096 characters per message
CAPTION_MAX = 1024  # characters of a photo caption (visible text, UTF-16)

NEU_WARTEN = 180  # seconds after the last new model: pictures are compared first (same woman, other ad)
NEU_PAUSE = 8.0  # seconds between two new models
NEU_WIEDER = 600  # seconds until the next try when Telegram does not answer
NEU_VERSUCHE = 5

FOTO_FORMATE = ("JPEG", "PNG", "WEBP")
FOTO_MAX = 10_000_000  # bytes, limit of Telegram
VORSCHAU = 400  # pixels: smaller pictures are only sent when there is nothing better

LISTS = ("merkliste", "besucht")
TOP = 5  # models per list of menue.yaml (its "anzahl")
T_CLOSE = "Beenden ✖️"
T_CLEAR = "Schließen & Beenden 🗑️"
T_CLOSED = "Menü geschlossen."
T_MERKLISTE = "Merkliste"
T_MERKLISTE_LEER = "Die Merkliste ist leer."
T_HEAD = "<b>{titel}</b> · {n} von {gesamt}"
T_BUSY = "Moment, die letzte Liste kommt noch."
T_GONE = "Das Profil gibt es nicht mehr."
T_MERKEN = ("⭐ Merken", "⭐ Gemerkt ✓")
T_SET = {("interessant", True): "Gemerkt.", ("interessant", False): "Von der Merkliste genommen."}


def preset_filter(preset: dict[str, Any], moeglichst: bool = False) -> dict[str, Any]:
    """Filter values of a menu entry (menue.yaml "bedingungen"); "vorlieben" become preference criteria.

    moeglichst: also its "moeglichst" entries (to underline them, not as conditions).
    """
    cond = dict(preset.get("bedingungen") or {})
    wants = [str(w) for w in cond.pop("vorlieben", None) or []]
    if moeglichst:
        wants += [str(w) for w in preset.get("moeglichst") or []]
    for i, want in enumerate(wants, start=1):
        cond[f"vorliebe_{i}"] = want
    return cond


def _chunks(items: list[str]) -> list[list[str]]:
    """Albums of at most 10 photos, as even as possible (a media group needs at least two)."""
    if not items:
        return []
    count = -(-len(items) // ALBUM)
    size, rest = divmod(len(items), count)
    out, start = [], 0
    for i in range(count):
        end = start + size + (1 if i < rest else 0)
        out.append(items[start:end])
        start = end
    return out


def _visible(text: str) -> int:
    """Length as Telegram counts it: text without HTML tags, in UTF-16 units."""
    plain = unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


def _join(main: list[str], vor: list[str], link: str) -> str:
    text = "\n".join(main)
    if vor:
        text += "\n\n" + "\n".join(vor)
    return text + (f"\n\n{link}" if link else "")


def _fit(main: list[str], link: str) -> tuple[str, list[str]]:
    """(caption with head and data, data lines that did not fit and come with the buttons)."""
    lines = list(main)
    while len(lines) > 1 and _visible(_join(lines, [], link)) > CAPTION_MAX - 2:
        lines.pop()
    dropped = [x for x in main[len(lines):] if x]
    return _join([*lines, "…"] if dropped else lines, [], link), dropped


def _teile(text: str) -> list[str]:
    """Text in messages of at most TEXT_MAX characters, broken between lines (each line closes its tags)."""
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + 1 + len(line) > TEXT_MAX:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    return [t for t in (*out, cur) if t.strip()]


def _ids(res: Any) -> list[int]:
    """Message ids of a send service response ({"chats": [{"message_id": id or [ids]}]})."""
    out: list[int] = []
    for chat in (res or {}).get("chats") or []:
        mid = chat.get("message_id")
        out += [int(i) for i in (mid if isinstance(mid, list) else [mid]) if i]
    return out


class Menue:
    """Listens to the menu command and the /nt_ buttons in one chat."""

    prefix = PREFIX

    def __init__(self, hass: HomeAssistant, coordinator: P6CompanionCoordinator) -> None:
        self.hass = hass
        self.c = coordinator
        opts = coordinator.config_entry.options
        self.chat = int(opts.get(OPT_TG_CHAT) or 0)
        self.entry_id = opts.get(OPT_TG_ENTRY) or None
        self._task: asyncio.Task | None = None
        self._fallback: list[list] = []  # without a database (tests)
        self._fallback_markiert: list[str] = []
        self.haus = HausDialog(self)

    @property
    def active(self) -> bool:
        return bool(self.chat)

    def t(self, key: str, **kw: Any) -> str:
        return self.c.maps.texte(key, **kw)

    @property
    def command(self) -> str:
        return "/" + self.t("telegram.befehl").strip().lstrip("/").lower()

    def _list_title(self, kind: str) -> str:
        return T_MERKLISTE if kind == "merkliste" else self.t("telegram.liste_besucht")

    def _set_text(self, flag: str, value: bool) -> str:
        if flag == "besucht":
            return self.t("telegram.gesetzt_besucht" if value else "telegram.entfernt_besucht")
        return T_SET[(flag, value)]

    @callback
    def async_start(self) -> list:
        self._bot_gewechselt()
        return [
            self.hass.bus.async_listen("telegram_command", self._on_command),
            self.hass.bus.async_listen("telegram_callback", self._on_callback),
            *self.haus.async_start(),
        ]

    @callback
    def _bot_gewechselt(self) -> None:
        """2.17: the menu has moved to another bot. Message ids count per bot: with those of the former one the
        clean-up would delete strange messages."""
        db = getattr(self.c, "db", None)
        if not isinstance(db, dict) or db.get("telegram_bot_menue") == self.entry_id:
            return
        if "telegram_bot_menue" in db:
            self._session.clear()
            self._markiert.clear()
        db["telegram_bot_menue"] = self.entry_id
        self._gespeichert()

    # ------------------------------------------------------------ telegram
    async def _call(self, service: str, data: dict[str, Any], response: bool = False) -> Any:
        if self.entry_id:
            data = {"config_entry_id": self.entry_id, **data}
        return await self.hass.services.async_call(
            TG, service, data, blocking=True, return_response=response or None
        )

    def _mein_bot(self, event: Event) -> bool:
        """With several bots in Home Assistant: the event is from the bot of this menu."""
        bot = (event.data.get("bot") or {}).get("config_entry_id")
        return not bot or not self.entry_id or bot == self.entry_id

    async def _send_lang(self, text: str, keyboard: list | None, uid: str) -> None:
        """Text of any length; the buttons are under the last message."""
        teile = _teile(text)
        for i, teil in enumerate(teile):
            await self._send(teil, keyboard if i == len(teile) - 1 else None, uid)

    async def _send(self, text: str, keyboard: list | None = None, uid: str | None = None,
                    session: bool = True) -> int | None:
        data: dict[str, Any] = {"chat_id": self.chat, "message": text, "parse_mode": "html",
                                "disable_web_page_preview": True}
        if keyboard is not None:
            data["inline_keyboard"] = keyboard
        ids = _ids(await self._call("send_message", data, True))
        if session:
            self._merken(ids, uid)
        return ids[0] if ids else None

    @property
    def _session(self) -> list[list]:
        """Messages since the last clean-up as [message id, model uid or None]; kept in the database."""
        db = getattr(self.c, "db", None)
        return db.setdefault("telegram_sitzung", []) if isinstance(db, dict) else self._fallback

    @property
    def _markiert(self) -> list[str]:
        """Models marked (interesting or visited) with a button since the last clean-up."""
        db = getattr(self.c, "db", None)
        return db.setdefault("telegram_markiert", []) if isinstance(db, dict) else self._fallback_markiert

    def _merken(self, ids: list[int], uid: str | None) -> None:
        self._session.extend([i, uid] for i in ids)
        self._gespeichert()

    def _gespeichert(self) -> None:
        if save := getattr(self.c, "_schedule_save", None):
            save()

    async def _clean_up(self) -> None:
        """Delete the messages of the session, except the cards of models marked with a button in it."""
        if self._task and not self._task.done():
            self._task.cancel()
        keep = {uid for uid in self._markiert
                if (rec := self.c.models.get(uid)) and (rec.get("interessant") or rec.get("besucht"))}
        for mid, uid in list(self._session):
            if uid in keep:
                continue
            try:
                await self._call("delete_message", {"chat_id": self.chat, "message_id": mid})
            except Exception as err:  # noqa: BLE001 - older than 48 hours or already gone
                _LOGGER.debug("Nachricht %s nicht geloescht: %s", mid, err)
        self._session.clear()
        self._markiert.clear()
        self._gespeichert()

    async def _edit(self, message_id: int, text: str, keyboard: list | None = None) -> None:
        await self._call("edit_message", {"chat_id": self.chat, "message_id": message_id, "message": text,
                                          "parse_mode": "html", "inline_keyboard": keyboard or [],
                                          "disable_web_page_preview": True})

    async def _answer(self, cb_id: str, text: str = "") -> None:
        await self._call("answer_callback_query", {"callback_query_id": cb_id, "message": text})

    # --------------------------------------------------------------- events
    async def _on_command(self, event: Event) -> None:
        d = event.data
        if not self._mein_bot(event):
            return
        if str(d.get("command") or "").lower() != self.command or int(d.get("chat_id") or 0) != self.chat:
            return
        if d.get("id"):
            self._merken([int(d["id"])], None)  # the command message itself goes with the clean-up too
        await self._menu()

    async def _on_callback(self, event: Event) -> None:
        d = event.data
        data = str(d.get("data") or "")
        if not self._mein_bot(event) or not data.startswith(PREFIX) or int(d.get("chat_id") or 0) != self.chat:
            return
        cb_id = str(d.get("id"))
        msg_id = int((d.get("message") or {}).get("message_id") or 0)
        action = data[len(PREFIX):]
        try:
            await self._button(cb_id, action, msg_id)
        except Exception:
            _LOGGER.exception("Telegram-Taste %s", data)

    async def _button(self, cb_id: str, action: str, msg_id: int) -> None:
        if action.startswith(HAUS):
            await self.haus.button(cb_id, action[len(HAUS):], msg_id)
            return
        if action == "schliessen":
            await self._answer(cb_id)
            await self._edit(msg_id, T_CLOSED)
            return
        if action == "aufraeumen":
            await self._answer(cb_id)
            await self._clean_up()
            return
        preset = action[1:].isdigit() and action.startswith("p") and int(action[1:]) < len(self.presets())
        if action in LISTS or preset:
            if self._task and not self._task.done():
                await self._answer(cb_id, T_BUSY)
                return
            await self._answer(cb_id)
            titel = (self._list_title(action) if action in LISTS else "") or str(self.presets()[int(action[1:])].get("name") or action)
            await self._edit(msg_id, f"<b>{escape(titel)}</b>")
            self._task = self.hass.async_create_background_task(self._send_list(action), "p6_companion telegram")
            return
        flag, _, uid = action.partition("_")
        flag = {"merken": "interessant", "besucht": "besucht"}.get(flag)
        rec = self.c.models.get(uid)
        if flag is None:
            await self._answer(cb_id)
            return
        if rec is None:
            await self._answer(cb_id, T_GONE)
            return
        value = not rec.get(flag)
        await self.c.async_set_flag(uid, flag, value)
        if value and uid not in self._markiert:  # marked in this session: her card survives the clean-up
            self._markiert.append(uid)
            self._gespeichert()
        await self._answer(cb_id, self._set_text(flag, value))
        await self._call("edit_replymarkup", {"chat_id": self.chat, "message_id": msg_id,
                                              "inline_keyboard": self._model_keys(uid)})

    # ----------------------------------------------------------------- menu
    def _counts(self) -> dict[str, int]:
        models = self.c.models.values()
        return {
            "auswahl": sum(1 for r in models if r.get("listed") and not r.get("dublette_von")),
            "merk": len(self.merkliste()),
            "besucht": len(self.besucht()),
        }

    def presets(self) -> list[dict[str, Any]]:
        return list((self.c.maps.menue or {}).get("eintraege") or [])

    async def _menu(self) -> None:
        buttons = [[str(p.get("name") or f"Liste {i + 1}"), f"{PREFIX}p{i}"] for i, p in enumerate(self.presets())]
        buttons += [[T_MERKLISTE, f"{PREFIX}merkliste"], [self._list_title("besucht"), f"{PREFIX}besucht"]]
        keys = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        keys.append([[T_CLOSE, f"{PREFIX}schliessen"], [T_CLEAR, f"{PREFIX}aufraeumen"]])
        await self._send(self.t("telegram.menue", **self._counts()), keys)

    # ---------------------------------------------------------------- lists
    def preset_liste(self, preset: dict[str, Any]) -> list[tuple[dict[str, Any], ranking.Match, dict[str, Any]]]:
        """Listed, not yet visited models that strictly meet the conditions; best match with the wishes first.

        moeglichst: entries of which at least one is offered; more of them rank higher.
        """
        cond = preset_filter(preset)
        marks = preset_filter(preset, moeglichst=True)  # what to underline
        wanted = [str(x) for x in preset.get("moeglichst") or []]
        f = self.c.filters
        mode = f.get("sortierung") or "entfernung"
        today = dt_util.now().date()
        out = []
        for rec in self.c.models.values():
            # 2.12.8: the same model on several sites is sent once, as the dashboard shows it
            if not rec.get("listed") or rec.get("besucht") or rec.get("uninteressant") or rec.get("dublette_von"):
                continue
            view = self.c.view(rec)
            if view.get("ausgeschlossen") or not ranking.erfuellt(view, cond):
                continue
            n = sum(1 for w in wanted if ranking.hat_vorliebe(view, w))
            if wanted and not n:
                continue
            m, _ = ranking.match(view, f, self.c.gewichte)
            out.append((view, m, marks, n))
        out.sort(key=lambda x: (-x[3], -x[1].score) + ranking._sort_key(x[0], mode, today))  # noqa: SLF001
        return [(v, m, c) for v, m, c, _ in out]

    def merkliste(self) -> list[dict[str, Any]]:
        recs = [r for r in self.c.models.values()
                if r.get("interessant") and not r.get("besucht") and not r.get("uninteressant") and not r.get("dublette_von")]
        views = [self.c.view(r) for r in recs]
        views.sort(key=lambda v: (v["status"] != "gelistet", v.get("distanz") is None, v.get("distanz") or 0))
        return views

    def besucht(self) -> list[dict[str, Any]]:
        views = [self.c.view(r) for r in self.c.models.values()
                 if r.get("besucht") and not r.get("uninteressant") and not r.get("dublette_von")]
        views.sort(key=lambda v: v.get("besucht_am") or "", reverse=True)
        return views

    async def _send_list(self, kind: str) -> None:
        try:
            if kind.startswith("p"):
                preset = self.presets()[int(kind[1:])]
                titel = str(preset.get("name") or kind)
                items = self.preset_liste(preset)
                limit = int((self.c.maps.menue or {}).get("anzahl") or TOP)
                empty = self.t("telegram.leer_preset")
            else:
                views = self.merkliste() if kind == "merkliste" else self.besucht()
                items = [(v, None, None) for v in views]
                titel, limit = self._list_title(kind), LIMIT
                empty = T_MERKLISTE_LEER if kind == "merkliste" else self.t("telegram.leer_besucht")
            if not items:
                await self._send(empty)
            else:
                shown = items[:limit]
                await self._send(T_HEAD.format(titel=escape(titel), n=len(shown), gesamt=len(items)))
                for i, (view, match, cond) in enumerate(shown):
                    if i:
                        await asyncio.sleep(PAUSE)
                    await self._send_model(view, match, cond)
        except Exception:
            _LOGGER.exception("Telegram-Liste %s", kind)
        await self._menu()

    # ---------------------------------------------------------------- model
    def _base_url(self) -> str:
        try:
            return get_url(self.hass, allow_external=False, allow_cloud=False, prefer_external=False)
        except NoURLAvailableError:
            return get_url(self.hass)

    def _model_keys(self, uid: str) -> list | None:
        rec = self.c.models.get(uid) or {}
        return [[[T_MERKEN[bool(rec.get("interessant"))], f"{PREFIX}merken_{uid}"],
                 [self.t("telegram.knopf_besucht_an" if rec.get("besucht") else "telegram.knopf_besucht"),
                  f"{PREFIX}besucht_{uid}"]]]

    async def _send_model(self, view: dict[str, Any], match: ranking.Match | None,
                          cond: dict[str, Any] | None = None) -> None:
        """Photos with the sedcard as their caption, then the buttons (an album cannot carry buttons).

        A caption holds at most 1024 characters: what does not fit (preferences, taboos) goes with the buttons.
        """
        main, vor, link = self.sedcard_parts(view, match, cond)
        keys = self._model_keys(view["uid"])
        photos = await self._fotos(view)
        uid = view["uid"]
        if not photos:
            await self._send_lang(_join(main, vor, link), keys, uid)
            return
        caption, rest = _join(main, vor, link), None
        if _visible(caption) > CAPTION_MAX:
            caption, dropped = _fit(main, link)
            rest = _join([main[0], *dropped], vor, "")
        gesendet = 0
        try:
            for i, album in enumerate(_chunks(photos)):
                await self._album(album, caption if i == 0 else None, None if rest or len(photos) > 1 else keys, uid)
                gesendet += 1
        except Exception as err:  # noqa: BLE001 - the sedcard still comes, as text
            _LOGGER.warning("Bilder von %s nicht gesendet: %s", view["uid"], err)
        if not gesendet:
            await self._send_lang(_join(main, vor, link), keys, uid)
            return
        if rest is not None:
            await self._send_lang(rest, keys, uid)
        elif len(photos) > 1 and keys:
            await self._send(main[0], keys, uid)

    async def _fotos(self, view: dict[str, Any]) -> list[str]:
        """Pictures that can be loaded and that Telegram accepts: a single bad one makes a whole album fail.

        Small previews of a result list and identical copies are left out when there are others.
        """
        uid, urls = view["uid"], view.get("bilder") or []
        base = self._base_url()
        fotos, vorschau, gesehen = [], [], set()
        for i, url in enumerate(urls):
            try:
                bild = await self.c.async_image(uid, i)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Bild %s/%s nicht ladbar: %s", uid, i, err)
                bild = None
            info = await self.hass.async_add_executor_job(bild_info, bild[0]) if bild else None
            if info is None or info[0] not in FOTO_FORMATE or len(bild[0]) > FOTO_MAX \
                    or info[1] + info[2] > 10000 or max(info[1:]) > 20 * min(info[1:]):
                _LOGGER.debug("Bild %s/%s ausgelassen: %s", uid, i, info)
                continue
            if (kopie := hash(bild[0])) in gesehen:
                continue
            gesehen.add(kopie)
            (vorschau if max(info[1:]) < VORSCHAU else fotos).append(base + url)
        return fotos or vorschau

    async def _album(self, urls: list[str], caption: str | None, keys: list | None, uid: str) -> None:
        """Send pictures as an album; a picture Telegram refuses is left out and the rest sent again."""
        urls = list(urls)
        while True:
            text = {"caption": caption, "parse_mode": "html"} if caption else {}
            try:
                if len(urls) == 1:
                    res = await self._call("send_photo", {
                        "chat_id": self.chat, "url": urls[0], "verify_ssl": False, "disable_notification": True,
                        **text, **({"inline_keyboard": keys} if keys else {})}, True)
                else:
                    media = [{"media_type": "photo", "url": u, "verify_ssl": False} for u in urls]
                    if caption:
                        media[0]["caption"] = caption
                    res = await self._call("send_media_group", {"chat_id": self.chat, "disable_notification": True,
                                                                "parse_mode": "html", "media": media}, True)
            except Exception as err:  # noqa: BLE001
                nr = re.search(r"#(\d+)", str(err))
                if len(urls) < 2 or not nr or not 1 <= int(nr.group(1)) <= len(urls):
                    raise
                _LOGGER.info("Bild %s von %s von Telegram abgelehnt: %s", nr.group(1), uid, err)
                urls.pop(int(nr.group(1)) - 1)
                continue
            self._merken(_ids(res), uid)
            return

    def sedcard_parts(self, view: dict[str, Any], match: ranking.Match | None,
                      cond: dict[str, Any] | None = None) -> tuple[list[str], list[str], str]:
        """(head and data lines, preference lines, link); the first line is the name.

        Underlined: what fulfils a wish of the filters or a condition of the menu entry (cond).
        """
        repl = self.c.maps.replace
        fmarks, vmarks = ranking.marks(view, self.c.filters)
        if cond:
            f2, v2 = ranking.marks(view, cond)
            fmarks, vmarks = fmarks | f2, vmarks | v2
        alter = view["sedcard"].get("alter")
        lines = [f"<b>{escape(view['name'])}{f', {alter}' if alter else ''}</b>"]
        where = [x for x in (view.get("haus"), view.get("ort"), km_text(view.get("distanz")),
                             SITE_NAMES.get(view["site"])) if x]
        lines.append(escape(" · ".join(where)))
        if view.get("anwesend"):
            lines.append("🟢 anwesend")
        if view.get("zeitraum"):
            lines.append(escape(view["zeitraum"]))
        if match is not None:
            treffer = "alle Kriterien" if match.exact else f"{match.hits} von {match.total} Kriterien"
            lines.append(f"🎯 {treffer}")
            fehlt = [c for c in match.missing if c not in match.tabus]
            if fehlt:
                lines.append(f"fehlt: {escape(', '.join(self._missing(fehlt)))}")
            if match.tabus:
                lines.append(f"Tabu: {escape(', '.join(self._missing(match.tabus)))}")
        if kontakt := kontakt_text(view):
            lines.append(kontakt)
        if view.get("besucht_am"):
            lines.append(escape(self.t("status.besucht_am_datum",
                                       datum=dt_util.parse_date(view["besucht_am"]).strftime("%d.%m.%Y"))))
        fields = visible_sedcard(view["sedcard"], self.c.hidden_fields, repl, view.get("anzeige"), fmarks)
        if fields:
            lines.append("")
            lines += [u_html(f"<b>{escape(repl.felder.get(label, label))}:</b> {escape(text)}")
                      for _, label, text in fields]
        vor = display_vorlieben(view["vorlieben"], view.get("aufpreise", {}), repl, self.c.hidden_vorlieben,
                                view.get("vorlieben_original"), vmarks, view.get("tabu_kategorien"))
        vor_lines = [u_html(f"<b>{escape(cat)}:</b> {escape(', '.join(items))}") for cat, items in vor
                     if not tabu_kat(cat, repl)]
        for cat, items in vor:  # taboos set apart, struck through: not to be read as offers
            if tabu_kat(cat, repl):
                vor_lines += [""] if vor_lines else []
                vor_lines.append(u_html(f"⛔ <b>{escape(cat)}:</b> <s>{escape(', '.join(items))}</s>"))
        links = view.get("links") or ([{"seite": SITE_NAMES.get(view["site"], view["site"]), "url": view["url"]}]
                                      if view.get("url") else [])
        link = " · ".join(f'<a href="{escape(x["url"], quote=True)}">Profil auf {escape(x["seite"])}</a>' for x in links)
        return lines, vor_lines, link

    def _missing(self, missing: list[str]) -> list[str]:
        repl = self.c.maps.replace
        out = []
        for crit in missing:
            if crit.startswith("vorliebe_"):
                want = str(self.c.filters.get(crit) or "")
                out.append(repl.item(want.split("|", 1)[-1]) if "|" in want else f"Vorliebe {crit[9:]}")
            else:
                label = ranking.CRITERIA[crit][0]
                out.append(repl.felder.get(label, label))
        return out


class Neuigkeiten(Menue):
    """2.16: sends every new model within the set distance with pictures and sedcard, without a sound.

    An own bot; it goes to every chat allowed there. The buttons need a bot that receives messages
    (not "broadcast"). Waiting models are kept in the database: a restart loses none.
    """

    def __init__(self, hass: HomeAssistant, coordinator: P6CompanionCoordinator) -> None:
        super().__init__(hass, coordinator)
        opts = coordinator.config_entry.options
        self.entry_id = opts.get(OPT_NEU_ENTRY) or None
        self.km = float(opts.get(OPT_NEU_KM) or DEFAULT_MAX_KM)
        self.alter = int(opts.get(OPT_NEU_ALTER) or 0)
        self.figur = opts.get(OPT_NEU_FIGUR) or ""
        self.aufpreis = set(opts.get(OPT_NEU_AUFPREIS) or [])
        self._unsub: Any = None

    @property
    def _bot(self) -> Any:
        return self.hass.config_entries.async_get_entry(self.entry_id) if self.entry_id else None

    @property
    def active(self) -> bool:
        return self._bot is not None

    @property
    def chats(self) -> list[int]:
        bot = self._bot
        return [int(s.data["chat_id"]) for s in bot.subentries.values() if s.data.get("chat_id")] if bot else []

    @property
    def offen(self) -> dict[str, int]:
        """Waiting models: uid -> failed tries."""
        return self.c.db.setdefault("telegram_neu", {})

    @callback
    def async_start(self) -> list:
        if self.offen:
            self._planen(NEU_WARTEN)
        # the menu answers the buttons of its own bot
        same = self.entry_id == self.c.config_entry.options.get(OPT_TG_ENTRY)
        return [self._stopp] + ([] if same else [self.hass.bus.async_listen("telegram_callback", self._on_callback)])

    @callback
    def _stopp(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @callback
    def _planen(self, sekunden: float) -> None:
        self._stopp()
        self._unsub = async_call_later(self.hass, sekunden, self._los)

    @callback
    def vormerken(self, uid: str) -> None:
        self.offen.setdefault(uid, 0)
        self._gespeichert()
        self._planen(NEU_WARTEN)

    @callback
    def _los(self, _now: Any) -> None:
        self._unsub = None
        if self._task and not self._task.done():
            self._planen(NEU_WARTEN)
            return
        self._task = self.c.config_entry.async_create_background_task(self.hass, self._senden(), "p6_companion neue Models")

    def _merken(self, ids: list[int], uid: str | None) -> None:
        """Not part of the session of the menu: its clean-up leaves these messages alone."""

    async def _on_callback(self, event: Event) -> None:
        chat = int(event.data.get("chat_id") or 0)
        action = str(event.data.get("data") or "").removeprefix(PREFIX)
        if chat in self.chats and action.startswith(("merken_", "besucht_")):
            taste = copy.copy(self)  # a report to another chat may be under way
            taste.chat = chat
            await Menue._on_callback(taste, event)  # noqa: SLF001

    def _model_keys(self, uid: str) -> list | None:
        bot = self._bot
        return None if bot is None or bot.data.get("platform") == "broadcast" else super()._model_keys(uid)

    async def _call(self, service: str, data: dict[str, Any], response: bool = False) -> Any:
        if service.startswith("send_"):
            data = {**data, "disable_notification": True}
        return await super()._call(service, data, response)

    def _im_umkreis(self, rec: dict[str, Any], view: dict[str, Any]) -> bool:
        if (km := view.get("distanz")) is not None:
            return km <= self.km
        subs = self.c.searches()  # distance unknown: the radius of the search counts
        return any(float(subs[s].data.get(CONF_MAX_KM) or 1e9) <= self.km for s in rec["searches"] if s in subs)

    def _im_alter(self, view: dict[str, Any]) -> bool:
        alter = view["sedcard"].get("alter")
        return not self.alter or not isinstance(alter, (int, float)) or alter <= self.alter

    def _figur_passt(self, view: dict[str, Any]) -> bool:
        """From the set level on (Skinny < Schlank < Normal ...); the level is the computed one of the sedcard."""
        level = view.get("figur")
        if self.figur not in LEVELS or level not in LEVELS:
            return True
        return LEVELS.index(level) >= LEVELS.index(self.figur)

    def _angebote_passen(self, recs: list[dict[str, Any]]) -> bool:
        """False: in one of her ads a chosen offer costs extra or is a taboo (not every site states these)."""
        if not self.aufpreis:
            return True
        views = [self.c.view(rec) for rec in recs]
        return not any(self.aufpreis & (set(v["aufpreise"]) | set(v["tabu_treffer"])) for v in views)

    def _zu_melden(self, uid: str) -> dict[str, Any] | None:
        """View of a model to report; None: gone, not wanted, too far away or known already from another ad."""
        rec = self.c.models.get(uid)
        if rec is None or not rec.get("listed") or rec.get("uninteressant") or rec.get("besucht"):
            return None
        top = self.c.models.get(self.c.group_of(uid)) or rec
        others = [r for r in (top, *self.c._others(top)) if r["uid"] != uid]  # noqa: SLF001
        for other in others:
            if other["uid"] not in self.offen or other is top:
                return None  # known, or reported under the shown ad
        view = self.c.view(rec)
        if view.get("ausgeschlossen") or not self._im_umkreis(rec, view) or not self._im_alter(view) \
                or not self._figur_passt(view) or not self._angebote_passen([rec, *others]):
            return None
        return view

    async def _senden(self) -> None:
        try:
            await self.c._hash_pictures()  # noqa: SLF001 - finds the same woman in another ad
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Bildvergleich vor der Meldung: %s", err)
        plan = {uid: self._zu_melden(uid) for uid in list(self.offen)}
        for uid, view in plan.items():
            if view is None:
                self.offen.pop(uid, None)
                continue
            try:
                for self.chat in self.chats:
                    await self._send_model(view, None)
            except Exception as err:  # noqa: BLE001
                tries = self.offen.get(uid, 0) + 1
                if tries >= NEU_VERSUCHE:
                    _LOGGER.warning("Neues Model %s nicht gemeldet: %s", uid, err)
                    self.offen.pop(uid, None)
                    continue
                self.offen[uid] = tries
                _LOGGER.info("Neues Model %s noch nicht gemeldet: %s", uid, err)
                self._planen(NEU_WIEDER)
                break
            self.offen.pop(uid, None)
            self._gespeichert()
            await asyncio.sleep(NEU_PAUSE)
        self._gespeichert()
