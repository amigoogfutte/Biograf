"""📺 Send til TV: afspil film fra NAS'en på en Chromecast via Home Assistant.

Telefonen/PC'en er kun fjernbetjening. Chromecasten henter selv filmen fra Home Assistant.
Hvor langt man er nået, gemmes her på serveren (så det virker, selvom telefonen er slukket),
og i serier startes næste afsnit automatisk.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from aiohttp import web

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)


def cast_enheder(hass: HomeAssistant) -> list[dict]:
    """Chromecasts/Google TV'er som Home Assistant kender – uden gamle dubletter der er utilgængelige."""
    reg = er.async_get(hass)
    dreg = dr.async_get(hass)
    ud: dict[str, dict] = {}
    kun_lyd = ("mini", "google home", "nest audio", "group", "gruppe", "speaker", "højttaler", "audio")
    for e in reg.entities.values():
        if e.domain != "media_player" or e.platform != "cast" or e.disabled:
            continue
        st = hass.states.get(e.entity_id)
        if st is None or st.state in ("unavailable", "unknown"):
            continue
        navn = st.attributes.get("friendly_name") or e.entity_id
        # Højttalere og grupper (Nest Mini, Google Home, "Hele hus") kan ikke vise video
        enhed = dreg.async_get(e.device_id) if e.device_id else None
        model = ((enhed.model if enhed else "") or "").lower()
        if any(k in model for k in kun_lyd) or "hub mini" in navn.lower():
            continue
        cur = ud.get(navn.lower())
        if cur is None or (cur["state"] == "off" and st.state != "off"):
            ud[navn.lower()] = {"id": e.entity_id, "navn": navn, "state": st.state}
    return sorted(ud.values(), key=lambda x: x["navn"].lower())


class TvStyring:
    """Holder øje med de film, der er sendt til et TV, og gemmer hvor langt man er nået."""

    def __init__(self, hass: HomeAssistant, bio) -> None:
        self.hass = hass
        self.bio = bio
        self.sessioner: dict[str, dict] = {}  # entity_id → {uid, fid, titel, start, sidst_pos, dur, slut_t}
        self._unsub = None

    def start(self):
        self._unsub = async_track_time_interval(self.hass, self._tjek, timedelta(seconds=10))
        return self._unsub

    def _base(self) -> str | None:
        try:
            return get_url(self.hass, allow_external=False, allow_cloud=False, allow_ip=True, prefer_external=False)
        except NoURLAvailableError:
            return None

    def _titel_for(self, fid: str):
        for t in self.bio.index["titler"]:
            for i, f in enumerate(t["filer"]):
                if f["id"] == fid:
                    return t, i
        return None, None

    async def afspil(self, entity_id: str, fid: str, start: float, uid: str) -> str | None:
        """Start filmen på TV'et. Returnerer en fejltekst eller None."""
        if entity_id not in {x["id"] for x in cast_enheder(self.hass)}:
            return "TV'et er ikke tændt eller findes ikke"
        if fid not in self.bio.filer:
            return "Filmen findes ikke"
        t, i = self._titel_for(fid)
        navn = (t.get("navn") if t else "") or "Film"
        meta = (self.bio.meta.get(t["id"]) or {}) if t else {}
        visnavn = meta.get("titel") or navn
        undertitel = t["filer"][i]["navn"] if t and len(t["filer"]) > 1 else (str(meta.get("aar")) if meta.get("aar") else "")
        extra = {"stream_type": "BUFFERED", "metadata": {"metadataType": 1, "title": visnavn, "subtitle": undertitel}}
        base = self._base()
        if base and meta.get("poster"):
            extra["thumb"] = f"{base}/api/biograf/billede/{meta['poster']}"
            extra["metadata"]["images"] = [{"url": extra["thumb"]}]
        if start and start > 5:
            extra["current_time"] = float(start)
        await self.hass.services.async_call(
            "media_player", "play_media",
            {"entity_id": entity_id, "media_content_id": f"/api/biograf/video/{fid}", "media_content_type": "video/mp4", "extra": extra},
            blocking=True,
        )
        self.sessioner[entity_id] = {"uid": uid, "fid": fid, "titel": t["id"] if t else None, "start": time.time(),
                                     "pos": float(start or 0), "dur": 0.0, "slut_t": None}
        return None

    async def styr(self, entity_id: str, handling: str, pos: float | None = None) -> None:
        if entity_id not in self.sessioner and entity_id not in {x["id"] for x in cast_enheder(self.hass)}:
            raise KeyError(entity_id)
        if handling == "stop":
            self._gem(entity_id)
            self.sessioner.pop(entity_id, None)
        tjeneste = {"pause": "media_pause", "play": "media_play", "stop": "media_stop", "seek": "media_seek"}[handling]
        data = {"entity_id": entity_id}
        if handling == "seek":
            data["seek_position"] = max(0.0, float(pos or 0))
        await self.hass.services.async_call("media_player", tjeneste, data, blocking=True)

    def _aktuel(self, entity_id: str) -> dict | None:
        """Hvad spiller TV'et lige nu (position regnet frem til nu)."""
        st = self.hass.states.get(entity_id)
        if st is None:
            return None
        a = st.attributes
        pos = a.get("media_position")
        upd = a.get("media_position_updated_at")
        if pos is not None and st.state == "playing" and upd:
            if isinstance(upd, str):
                upd = dt_util.parse_datetime(upd)
            if isinstance(upd, datetime):
                pos += max(0.0, (dt_util.utcnow() - upd).total_seconds())
        return {"state": st.state, "pos": pos, "dur": a.get("media_duration"), "indhold": a.get("media_content_id") or "",
                "navn": a.get("friendly_name") or entity_id}

    def status(self, entity_id: str) -> dict:
        s = self.sessioner.get(entity_id)
        a = self._aktuel(entity_id)
        if a is None:
            return {"aktiv": False}
        vores = bool(s) and s["fid"] in a["indhold"]
        return {"aktiv": vores, "state": a["state"], "pos": a["pos"] if vores else None, "dur": a["dur"] if vores else None,
                "fid": s["fid"] if s else None, "tv": a["navn"]}

    def aktive(self, uid: str) -> list[dict]:
        ud = []
        for eid, s in self.sessioner.items():
            if s["uid"] != uid:
                continue
            st = self.status(eid)
            if st.get("aktiv"):
                ud.append(dict(st, id=eid))
        return ud

    def _gem(self, entity_id: str, slut: bool = False) -> None:
        s = self.sessioner.get(entity_id)
        if not s:
            return
        pos, dur = s.get("pos") or 0, s.get("dur") or 0
        if not dur:
            return
        er_set = slut or pos / dur > 0.93
        self.bio.saet_fremgang(s["uid"], [{"id": s["fid"], "pos": 0 if er_set else pos, "dur": dur, "set": er_set,
                                            "t": int(time.time() * 1000)}])

    @callback
    def _tjek(self, _now=None) -> None:
        self.hass.async_create_background_task(self._tjek_async(), "biograf_tv_tjek")

    async def _tjek_async(self) -> None:
        for eid in list(self.sessioner):
            s = self.sessioner[eid]
            a = self._aktuel(eid)
            if a is None:
                continue
            vores = s["fid"] in a["indhold"]
            if vores and a["pos"] is not None:
                s["pos"], s["dur"] = float(a["pos"]), float(a["dur"] or s["dur"] or 0)
                s["slut_t"] = None
                if a["state"] in ("playing", "paused"):
                    await self.hass.async_add_executor_job(self._gem, eid)
                    continue
            # Filmen spiller ikke længere: færdig, stoppet eller noget andet er startet på TV'et
            if time.time() - s["start"] < 30:
                continue  # Chromecasten er stadig ved at starte
            naesten_slut = s["dur"] and s["pos"] / s["dur"] > 0.93
            await self.hass.async_add_executor_job(self._gem, eid, bool(naesten_slut))
            self.sessioner.pop(eid, None)
            if naesten_slut:
                await self._naeste(eid, s)

    async def _naeste(self, eid: str, s: dict) -> None:
        """I serier: start næste afsnit af sig selv."""
        t, i = self._titel_for(s["fid"])
        if not t or t["type"] == "film" or i is None or i + 1 >= len(t["filer"]):
            return
        a = self._aktuel(eid)
        if a and a["indhold"] and s["fid"] not in a["indhold"] and a["state"] == "playing":
            return  # nogen har startet noget andet
        try:
            await self.afspil(eid, t["filer"][i + 1]["id"], 0, s["uid"])
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Biograf: kunne ikke starte næste afsnit på %s", eid, exc_info=True)


def views(hass: HomeAssistant, bio, tv: TvStyring, base_view):
    class TvListeView(base_view):
        url = "/api/biograf/tv"
        name = "api:biograf:tv"

        async def get(self, request: web.Request) -> web.Response:
            return self.json({"tv": cast_enheder(hass), "aktive": tv.aktive(request["hass_user"].id)})

    class TvAfspilView(base_view):
        url = "/api/biograf/tv/afspil"
        name = "api:biograf:tv:afspil"

        async def post(self, request: web.Request) -> web.Response:
            try:
                obj = await request.json()
            except ValueError:
                return self.json_message("Ugyldig JSON", 400)
            if not isinstance(obj, dict) or not isinstance(obj.get("tv"), str) or not isinstance(obj.get("fid"), str):
                return self.json_message("Forkert indhold", 400)
            try:
                fejl = await tv.afspil(obj["tv"], obj["fid"], float(obj.get("start") or 0), request["hass_user"].id)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Biograf: kunne ikke sende til TV: %s", err)
                return self.json_message(f"TV'et svarede ikke: {err}", 502)
            if fejl:
                return self.json_message(fejl, 400)
            return self.json({"ok": True})

    class TvStyrView(base_view):
        url = "/api/biograf/tv/styr"
        name = "api:biograf:tv:styr"

        async def post(self, request: web.Request) -> web.Response:
            try:
                obj = await request.json()
            except ValueError:
                return self.json_message("Ugyldig JSON", 400)
            if not isinstance(obj, dict) or obj.get("handling") not in ("pause", "play", "stop", "seek") or not isinstance(obj.get("tv"), str):
                return self.json_message("Forkert indhold", 400)
            try:
                await tv.styr(obj["tv"], obj["handling"], obj.get("pos"))
            except KeyError:
                return self.json_message("Ukendt TV", 404)
            except Exception as err:  # noqa: BLE001
                return self.json_message(f"TV'et svarede ikke: {err}", 502)
            return self.json(tv.status(obj["tv"]))

    class TvStatusView(base_view):
        url = "/api/biograf/tv/status"
        name = "api:biograf:tv:status"

        async def get(self, request: web.Request) -> web.Response:
            eid = request.query.get("tv") or ""
            if not eid.startswith("media_player."):
                return self.json_message("Ukendt TV", 400)
            return self.json(tv.status(eid))

    return [TvListeView(hass, bio), TvAfspilView(hass, bio), TvStyrView(hass, bio), TvStatusView(hass, bio)]
