"""Biograf: film og serier fra NAS'en – med covers, beskrivelser og afspilning på telefon og PC.

Filmmappen læses via Home Assistants netværkslager (fx /media/film/Film). Covers og beskrivelser
hentes fra TMDB (themoviedb.org). Hver bruger har sin egen "fortsæt hvor du slap".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import timedelta
from pathlib import Path

from aiohttp import web

from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval

from . import scanner, tv as tv_mod
from .const import APP_URL, DOMAIN, PANEL_URL_PATH, SCAN_HVER_TIME, STI_FORSLAG, STORAGE_DIR, UDELUK_STANDARD, VERSION
from .tmdb import Tmdb, TmdbFejl

_LOGGER = logging.getLogger(__name__)
WWW = Path(__file__).parent / "www"
_FID_RE = re.compile(r"^s?[0-9a-f]{15,16}$")
_BILLED_RE = re.compile(r"^[0-9a-f]{20}\.jpg$")
_USER_RE = re.compile(r"^[A-Za-z0-9]{8,64}$")


_GENRE_RET = {"sci-fi": "Science fiction", "science-fiction": "Science fiction", "war": "Krig", "politics": "Politik",
              "kids": "Børn", "adventure": "Eventyr", "fantasy": "Fantasy", "action": "Action", "eventyr": "Eventyr",
              "krig": "Krig", "politik": "Politik"}


_JULEKALENDER_RE = re.compile(r"jul\w*\s*kalend", re.I)


def _rens_genrer(genrer) -> list[str]:
    """TMDB's tv-genrer er sammensatte ("Action & Adventure") – del dem op, så film og serier deler genrer."""
    ud: list[str] = []
    for g in genrer or []:
        for del_ in re.split(r"\s*&\s*", str(g)):
            del_ = del_.strip()
            if not del_:
                continue
            del_ = _GENRE_RET.get(del_.lower(), del_[:1].upper() + del_[1:])
            if del_ not in ud:
                ud.append(del_)
    return ud


def _laes_json(f: Path, standard):
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else standard
    except (OSError, ValueError):
        _LOGGER.warning("Biograf: kunne ikke læse %s", f)
        return standard


def _skriv_json(f: Path, data) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)


class Biograf:
    """Holder styr på oversigten over film, TMDB-oplysninger og hvor langt hver bruger er nået."""

    def __init__(self, hass: HomeAssistant, root: str) -> None:
        self.hass = hass
        self.root = Path(root)
        self.billeder = self.root / "billeder"
        self._laas = threading.Lock()
        self._kører = asyncio.Lock()
        self.indst: dict = {}
        self.index: dict = {"titler": [], "kategorier": [], "scannet": 0}
        self.filer: dict[str, str] = {}
        self.meta: dict[str, dict] = {}
        self.meta_ver = 0
        self.status = {"scanner": False, "tmdb": False, "tmdbFaerdig": 0, "tmdbIalt": 0, "fejl": "", "tmdbFejl": ""}
        self._cache_bib: tuple[str, bytes] | None = None

    # ---------------------------------------------------------------- opstart / indstillinger
    def load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.billeder.mkdir(exist_ok=True)
        self.indst = _laes_json(self.root / "indstillinger.json", {})
        if not self.indst.get("hemmelig"):
            self.indst["hemmelig"] = secrets.token_hex(16)
        if not self.indst.get("sti"):
            self.indst["sti"] = next((s for s in STI_FORSLAG if os.path.isdir(s)), STI_FORSLAG[0])
        self.indst.setdefault("udeluk", list(UDELUK_STANDARD))
        self.indst.setdefault("tmdb", "")
        _skriv_json(self.root / "indstillinger.json", self.indst)
        gemt = _laes_json(self.root / "oversigt.json", {})
        if isinstance(gemt, dict) and gemt.get("titler") is not None:
            self.index = {k: gemt.get(k) for k in ("titler", "kategorier", "scannet")}
            self.filer = gemt.get("filer") or {}
        self.meta = _laes_json(self.root / "tmdb.json", {})
        # Samlinger hentet før v1.2 har ingen genrer – hent dem igen
        for k in [k for k, v in self.meta.items() if v.get("status") == "auto" and (v.get("tmdb") or {}).get("type") == "collection" and not v.get("genrer")]:
            self.meta.pop(k)
        self.egne_genrer: dict[str, list[str]] = _laes_json(self.root / "genrer.json", {})

    def saet_genrer(self, titel_id: str, genrer: list[str]) -> None:
        with self._laas:
            rene = []
            for g in genrer:
                g = str(g).strip()[:40]
                if g and g.lower() not in [r.lower() for r in rene]:
                    rene.append(g[:1].upper() + g[1:])
            if rene:
                self.egne_genrer[titel_id] = rene[:8]
            else:
                self.egne_genrer.pop(titel_id, None)
            self.meta_ver += 1
            self._cache_bib = None
            _skriv_json(self.root / "genrer.json", self.egne_genrer)

    def gem_indstillinger(self, nye: dict) -> None:
        with self._laas:
            if "sti" in nye:
                self.indst["sti"] = str(nye["sti"]).strip().rstrip("/") or self.indst["sti"]
            if "tmdb" in nye:
                self.indst["tmdb"] = str(nye["tmdb"]).strip()
            if "udeluk" in nye and isinstance(nye["udeluk"], list):
                self.indst["udeluk"] = [str(u).strip() for u in nye["udeluk"] if str(u).strip()]
            _skriv_json(self.root / "indstillinger.json", self.indst)

    def mapper_i_sti(self) -> dict:
        """Til ⚙️: findes stien, og hvilke mapper ligger der (hjælp til at finde den rigtige)."""
        sti = self.indst.get("sti") or ""
        ok = os.path.isdir(sti)
        forslag = []
        for base in ("/media", "/share"):
            try:
                for e in os.scandir(base):
                    if e.is_dir() and not e.name.startswith("."):
                        forslag.append(e.path)
                        try:
                            forslag += [u.path for u in os.scandir(e.path) if u.is_dir() and not u.name.startswith((".", "@", "#"))][:30]
                        except OSError:
                            pass
            except OSError:
                pass
        return {"sti": sti, "findes": ok, "forslag": forslag[:80]}

    # ---------------------------------------------------------------- scanning
    def _scan(self) -> None:
        sti = self.indst["sti"]
        res = scanner.scan(sti, self.indst["hemmelig"], self.indst.get("udeluk") or [])
        with self._laas:
            self.filer = res.pop("filer")
            self.index = {"titler": res["titler"], "kategorier": res["kategorier"], "scannet": int(time.time() * 1000)}
            self._cache_bib = None
            _skriv_json(self.root / "oversigt.json", dict(self.index, filer=self.filer))
        _LOGGER.info("Biograf: fandt %s titler (%s filer) i %s", len(res["titler"]), len(self.filer), sti)

    async def opdater(self, kun_tmdb: bool = False) -> None:
        """Scan NAS'en og hent det der mangler fra TMDB. Kører kun én ad gangen."""
        if self._kører.locked():
            return
        async with self._kører:
            if not kun_tmdb:
                self.status.update(scanner=True, fejl="")
                try:
                    await self.hass.async_add_executor_job(self._scan)
                except FileNotFoundError as err:
                    self.status["fejl"] = str(err)
                    _LOGGER.warning("Biograf: %s", err)
                except Exception as err:  # noqa: BLE001 – vis fejlen i appen i stedet for at gå ned
                    self.status["fejl"] = f"Scanning fejlede: {err}"
                    _LOGGER.exception("Biograf: scanning fejlede")
                finally:
                    self.status["scanner"] = False
            await self._hent_tmdb()

    async def _hent_tmdb(self) -> None:
        noegle = self.indst.get("tmdb")
        if not noegle:
            return
        t = Tmdb(async_get_clientsession(self.hass), noegle)
        mangler = [x for x in self.index["titler"] if x["id"] not in self.meta]
        self.status.update(tmdb=True, tmdbFaerdig=0, tmdbIalt=len(mangler), tmdbFejl="")
        try:
            for i, titel in enumerate(mangler):
                try:
                    m = await self._match(t, titel)
                except TmdbFejl as err:
                    self.status["tmdbFejl"] = str(err)
                    break
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Biograf: TMDB fejl for %s: %s", titel["navn"], err)
                    continue
                self.meta[titel["id"]] = m
                self.meta_ver += 1
                self._cache_bib = None
                self.status["tmdbFaerdig"] = i + 1
                if i % 20 == 19:
                    await self.hass.async_add_executor_job(_skriv_json, self.root / "tmdb.json", self.meta)
                await asyncio.sleep(0.1)
        finally:
            await self.hass.async_add_executor_job(_skriv_json, self.root / "tmdb.json", self.meta)
            self.status["tmdb"] = False

    @staticmethod
    def _bedste(res: list[dict], tekst: str, aar: int | None) -> dict | None:
        if not res:
            return None
        lt = tekst.lower().replace("-", " ")

        def point(r):
            p = 0
            for n in (r["titel"], r["org"]):
                n = (n or "").lower().replace("-", " ")
                if n == lt:
                    p += 10
                elif n.startswith(lt) or lt.startswith(n):
                    p += 3
            if aar and r.get("aar") == aar:
                p += 5
            return p
        return max(res[:8], key=lambda r: (point(r), -res.index(r)))

    async def _match(self, t: Tmdb, titel: dict) -> dict:
        tekst, aar = titel["soeg"]
        if titel["type"] == "film":
            rækkefølge = ("movie", "tv")
        elif titel["type"] == "serie":
            rækkefølge = ("tv", "movie")
        else:
            rækkefølge = ("collection", "movie", "tv")
        for typ in rækkefølge:
            res = await t.soeg(tekst, typ, aar)
            valgt = self._bedste(res, tekst if typ != "collection" else tekst, aar)
            if valgt:
                return await self._gem_detaljer(t, valgt["id"], typ, "auto")
        return {"status": "ingen", "soegt": int(time.time() * 1000)}

    async def _gem_detaljer(self, t: Tmdb, tmdb_id: int, typ: str, status: str) -> dict:
        d = await t.detaljer(tmdb_id, typ)
        if not d:
            return {"status": "ingen", "soegt": int(time.time() * 1000)}
        for felt, str_ in (("poster", "w342"), ("baggrund", "w1280")):
            sti = d.pop(felt + "_sti", None)
            if not sti:
                continue
            navn = hashlib.sha1(f"{str_}{sti}".encode()).hexdigest()[:20] + ".jpg"
            f = self.billeder / navn
            if not await self.hass.async_add_executor_job(f.exists):
                data = await t.billede(sti, str_)
                if data:
                    await self.hass.async_add_executor_job(f.write_bytes, data)
                else:
                    continue
            d[felt] = navn
        d["status"] = status
        d["soegt"] = int(time.time() * 1000)
        return d

    async def ret(self, titel_id: str, tmdb_id: int | None, typ: str | None) -> dict:
        """Vælg selv den rigtige film i TMDB (eller fjern match med tmdb_id=None)."""
        if not any(x["id"] == titel_id for x in self.index["titler"]):
            raise KeyError(titel_id)
        if tmdb_id is None:
            m = {"status": "ingen", "manuel": True, "soegt": int(time.time() * 1000)}
        else:
            m = await self._gem_detaljer(Tmdb(async_get_clientsession(self.hass), self.indst.get("tmdb")), tmdb_id, typ, "manuel")
        self.meta[titel_id] = m
        self.meta_ver += 1
        self._cache_bib = None
        await self.hass.async_add_executor_job(_skriv_json, self.root / "tmdb.json", self.meta)
        return m

    def nulstil_auto(self) -> None:
        """Glem alle automatiske TMDB-match (manuelle beholdes), så de søges igen."""
        self.meta = {k: v for k, v in self.meta.items() if v.get("status") == "manuel" or v.get("manuel")}
        self.meta_ver += 1
        self._cache_bib = None
        _skriv_json(self.root / "tmdb.json", self.meta)

    # ---------------------------------------------------------------- til appen
    def etag(self) -> str:
        return f"{self.index.get('scannet', 0)}-{self.meta_ver}-{len(self.meta)}"

    def bibliotek(self) -> bytes:
        tag = self.etag()
        if self._cache_bib and self._cache_bib[0] == tag:
            return self._cache_bib[1]
        titler = []
        antal: dict[str, int] = {}
        uden = 0
        for x in self.index["titler"]:
            m = self.meta.get(x["id"]) or {}
            t = {k: v for k, v in x.items() if k != "soeg"}
            t["filer"] = [{k: v for k, v in f.items() if k != "thumb"} | ({"thumb": f"/api/biograf/thumb/{f['id']}"} if f.get("thumb") else {})
                          for f in x["filer"]]
            if m.get("status") in ("auto", "manuel"):
                info = {k: m.get(k) for k in ("titel", "org", "aar", "aarTil", "handling", "genrer", "tid", "score",
                                              "instruktoer", "skuespillere", "dele", "saesoner", "tmdb") if m.get(k)}
                info["manuel"] = m.get("status") == "manuel"
                t["info"] = info
                if m.get("poster"):
                    t["poster"] = f"/api/biograf/billede/{m['poster']}"
                if m.get("baggrund"):
                    t["baggrund"] = f"/api/biograf/billede/{m['baggrund']}"
            elif m.get("status") == "ingen":
                t["info"] = {"ingen": True}
            egne = self.egne_genrer.get(x["id"])
            genrer = egne or _rens_genrer(m.get("genrer") if m.get("status") in ("auto", "manuel") else None)
            # Alt i julekalender-mappen på NAS'en får altid genren "Julekalender"
            if _JULEKALENDER_RE.search(x.get("kategori") or "") and "Julekalender" not in genrer:
                genrer = ["Julekalender", *genrer]
            t["genrer"] = genrer
            if egne:
                t["egneGenrer"] = True
            for g in genrer:
                antal[g] = antal.get(g, 0) + 1
            if not genrer:
                uden += 1
            if "poster" not in t:
                thumb = next((f["thumb"] for f in t["filer"] if f.get("thumb")), None)
                if thumb:
                    t["thumb"] = thumb
            titler.append(t)
        genreliste = [{"navn": g, "antal": n} for g, n in sorted(antal.items(), key=lambda x: (-x[1], x[0]))]
        data = json.dumps({"etag": tag, "titler": titler, "kategorier": self.index["kategorier"], "genrer": genreliste, "udenGenre": uden,
                           "scannet": self.index.get("scannet", 0)}, ensure_ascii=False).encode("utf-8")
        self._cache_bib = (tag, data)
        return data

    # ---------------------------------------------------------------- dubletter
    def dubletter(self) -> list[dict]:
        """Grupper af titler der ser ud til at være den samme film/serie flere steder på NAS'en."""
        rod = self.indst.get("sti") or ""
        titler = self.index["titler"]
        foraelder = {t["id"]: t["id"] for t in titler}

        def find(a):
            while foraelder[a] != a:
                foraelder[a] = foraelder[foraelder[a]]
                a = foraelder[a]
            return a

        grunde: dict[tuple, set] = {}

        def forbind(ids: list[str], grund: str) -> None:
            for b in ids[1:]:
                ra, rb = find(ids[0]), find(b)
                if ra != rb:
                    foraelder[rb] = ra
            for i in ids:
                grunde.setdefault(i, set()).add(grund)

        def saml(noegle_fn, grund):
            g: dict = {}
            for t in titler:
                k = noegle_fn(t)
                if k:
                    g.setdefault(k, []).append(t["id"])
            for ids in g.values():
                if len(set(ids)) > 1:
                    forbind(list(dict.fromkeys(ids)), grund)

        def tmdb_noegle(t):
            m = self.meta.get(t["id"]) or {}
            if m.get("status") in ("auto", "manuel") and m.get("tmdb"):
                return (m["tmdb"].get("type"), m["tmdb"].get("id"))
            return None

        saml(tmdb_noegle, "Samme film i TMDB")
        saml(lambda t: (t["soeg"][0].lower().strip(), t["soeg"][1]) if t["soeg"][0] and len(t["soeg"][0]) > 2 else None, "Samme navn")
        # Helt ens filer (samme størrelse ned til byten) – næsten sikkert en kopi
        str_map: dict[int, list[str]] = {}
        for t in titler:
            for f in t["filer"]:
                if (f.get("str") or 0) > 50_000_000:
                    str_map.setdefault(f["str"], []).append(t["id"])
        for ids in str_map.values():
            ids = list(dict.fromkeys(ids))
            if len(ids) > 1:
                forbind(ids, "Ens filstørrelse (kopi)")

        grupper: dict[str, list[str]] = {}
        for t in titler:
            grupper.setdefault(find(t["id"]), []).append(t["id"])
        tmap = {t["id"]: t for t in titler}
        ud = []
        for ids in grupper.values():
            if len(ids) < 2:
                continue
            poster = []
            for i in ids:
                t = tmap[i]
                f0 = self.filer.get(t["filer"][0]["id"], "")
                rel = os.path.relpath(f0, rod) if f0 and rod else ""
                if len(t["filer"]) > 1:
                    rel = os.path.dirname(rel)
                m = self.meta.get(i) or {}
                poster.append({"id": i, "navn": t["navn"], "tmdbTitel": m.get("titel"), "aar": m.get("aar"),
                               "sti": rel.replace(os.sep, "/"), "filer": len(t["filer"]),
                               "str": sum(f.get("str") or 0 for f in t["filer"]), "grunde": sorted(grunde.get(i, []))})
            poster.sort(key=lambda p: p["sti"].lower())
            ud.append({"titel": poster[0]["tmdbTitel"] or poster[0]["navn"], "poster": poster,
                       "sikker": any("kopi" in g or "TMDB" in g for p in poster for g in p["grunde"])})
        ud.sort(key=lambda g: (not g["sikker"], g["titel"].lower()))
        return ud

    # ---------------------------------------------------------------- fremgang pr. bruger
    def _fremgang_fil(self, uid: str) -> Path:
        return self.root / "fremgang" / f"{uid}.json"

    def fremgang(self, uid: str) -> dict:
        return _laes_json(self._fremgang_fil(uid), {})

    def saet_fremgang(self, uid: str, poster: list) -> dict:
        with self._laas:
            d = self.fremgang(uid)
            for p in poster:
                if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not _FID_RE.match(p["id"]):
                    continue
                cur = d.get(p["id"]) or {}
                if (p.get("t") or 0) < (cur.get("t") or 0):
                    continue
                if p.get("slet"):
                    d.pop(p["id"], None)
                    continue
                d[p["id"]] = {"pos": round(float(p.get("pos") or 0), 1), "dur": round(float(p.get("dur") or 0), 1),
                              "set": bool(p.get("set")), "t": int(p.get("t") or time.time() * 1000)}
            _skriv_json(self._fremgang_fil(uid), d)
            return d


# ==================================================================== HTTP


class _View(HomeAssistantView):
    requires_auth = True

    def __init__(self, hass: HomeAssistant, bio: Biograf) -> None:
        self.hass = hass
        self.bio = bio


async def _er_admin(request) -> bool:
    return bool(request["hass_user"].is_admin)


class BibliotekView(_View):
    url = "/api/biograf/bibliotek"
    name = "api:biograf:bibliotek"

    async def get(self, request: web.Request) -> web.Response:
        if request.query.get("har") == self.bio.etag():
            return self.json({"uaendret": True, "status": self.bio.status})
        data = await self.hass.async_add_executor_job(self.bio.bibliotek)
        r = web.Response(body=data, content_type="application/json")
        r.enable_compression()
        return r


class StatusView(_View):
    url = "/api/biograf/status"
    name = "api:biograf:status"

    async def get(self, request: web.Request) -> web.Response:
        admin = await _er_admin(request)
        mapper = await self.hass.async_add_executor_job(self.bio.mapper_i_sti)
        ix = self.bio.index
        meta = self.bio.meta
        fundet = sum(1 for t in ix["titler"] if (meta.get(t["id"]) or {}).get("status") in ("auto", "manuel"))
        ud = {"version": VERSION, "status": self.bio.status, "titler": len(ix["titler"]), "filer": len(self.bio.filer),
              "fundet": fundet, "scannet": ix.get("scannet", 0), "sti": mapper["sti"], "stiFindes": mapper["findes"],
              "harTmdb": bool(self.bio.indst.get("tmdb")), "udeluk": self.bio.indst.get("udeluk") or [], "admin": admin,
              "etag": self.bio.etag()}
        if admin:
            ud["forslag"] = mapper["forslag"]
        return self.json(ud)


class IndstillingerView(_View):
    url = "/api/biograf/indstillinger"
    name = "api:biograf:indstillinger"

    async def post(self, request: web.Request) -> web.Response:
        if not await _er_admin(request):
            return self.json_message("Kun for administratorer", 403)
        try:
            obj = await request.json()
        except ValueError:
            return self.json_message("Ugyldig JSON", 400)
        if not isinstance(obj, dict):
            return self.json_message("Forkert indhold", 400)
        if obj.get("tmdb"):
            try:
                await Tmdb(async_get_clientsession(self.hass), obj["tmdb"]).test()
            except TmdbFejl as err:
                return self.json_message(str(err), 400)
            except Exception:  # noqa: BLE001
                return self.json_message("Kunne ikke nå TMDB – prøv igen", 502)
        gammel_sti = self.bio.indst.get("sti")
        gammel_udeluk = self.bio.indst.get("udeluk")
        await self.hass.async_add_executor_job(self.bio.gem_indstillinger, obj)
        skan = gammel_sti != self.bio.indst.get("sti") or gammel_udeluk != self.bio.indst.get("udeluk")
        self.hass.async_create_background_task(self.bio.opdater(kun_tmdb=not skan), "biograf_opdater")
        return self.json({"ok": True})


class ScanView(_View):
    url = "/api/biograf/scan"
    name = "api:biograf:scan"

    async def post(self, request: web.Request) -> web.Response:
        try:
            obj = await request.json()
        except ValueError:
            obj = {}
        if isinstance(obj, dict) and obj.get("tmdbIgen"):
            if not await _er_admin(request):
                return self.json_message("Kun for administratorer", 403)
            await self.hass.async_add_executor_job(self.bio.nulstil_auto)
        self.hass.async_create_background_task(self.bio.opdater(), "biograf_opdater")
        return self.json({"ok": True})


class AfspilView(_View):
    """Giver en tidsbegrænset adresse til videoen, så <video> kan afspille uden login-header."""

    url = "/api/biograf/afspil/{fid}"
    name = "api:biograf:afspil"

    async def get(self, request: web.Request, fid: str) -> web.Response:
        if not _FID_RE.match(fid) or fid not in self.bio.filer:
            return self.json_message("Findes ikke", 404)
        url = async_sign_path(self.hass, f"/api/biograf/video/{fid}", timedelta(hours=12))
        return self.json({"url": url})


class VideoView(_View):
    url = "/api/biograf/video/{fid}"
    name = "api:biograf:video"

    async def get(self, request: web.Request, fid: str) -> web.StreamResponse:
        sti = self.bio.filer.get(fid) if _FID_RE.match(fid) else None
        if not sti or not await self.hass.async_add_executor_job(os.path.isfile, sti):
            return self.json_message("Filen findes ikke på NAS'en", 404)
        return web.FileResponse(sti, chunk_size=256 * 1024, headers={"Cache-Control": "private, max-age=3600"})


class BilledeView(HomeAssistantView):
    """Covers fra TMDB, gemt i /config/biograf/billeder. Navnene kan ikke gættes."""

    url = "/api/biograf/billede/{navn}"
    name = "api:biograf:billede"
    requires_auth = False

    def __init__(self, bio: Biograf) -> None:
        self.bio = bio

    async def get(self, request: web.Request, navn: str) -> web.StreamResponse:
        if not _BILLED_RE.match(navn):
            return web.Response(status=404)
        f = self.bio.billeder / navn
        if not f.exists():
            return web.Response(status=404)
        return web.FileResponse(f, headers={"Cache-Control": "public, max-age=31536000, immutable"})


class ThumbView(HomeAssistantView):
    """Billedet NAS'en selv har lavet af filmen (.thumb-mappen) – bruges når TMDB ikke kender filmen."""

    url = "/api/biograf/thumb/{fid}"
    name = "api:biograf:thumb"
    requires_auth = False

    def __init__(self, hass: HomeAssistant, bio: Biograf) -> None:
        self.hass = hass
        self.bio = bio

    async def get(self, request: web.Request, fid: str) -> web.StreamResponse:
        sti = self.bio.filer.get(fid) if _FID_RE.match(fid) else None
        if not sti:
            return web.Response(status=404)
        d, n = os.path.split(sti)
        f = os.path.join(d, ".thumb", n + ".jpg")
        if not await self.hass.async_add_executor_job(os.path.isfile, f):
            return web.Response(status=404)
        return web.FileResponse(f, headers={"Cache-Control": "public, max-age=604800"})


class SoegView(_View):
    url = "/api/biograf/soeg"
    name = "api:biograf:soeg"

    async def get(self, request: web.Request) -> web.Response:
        q = (request.query.get("q") or "").strip()
        typ = request.query.get("type") or "movie"
        if typ not in ("movie", "tv", "collection") or not q:
            return self.json({"resultater": []})
        if not self.bio.indst.get("tmdb"):
            return self.json_message("Der er ingen TMDB-nøgle endnu (⚙️)", 400)
        try:
            res = await Tmdb(async_get_clientsession(self.hass), self.bio.indst["tmdb"]).soeg(q, typ)
        except TmdbFejl as err:
            return self.json_message(str(err), 400)
        except Exception:  # noqa: BLE001
            return self.json_message("Kunne ikke nå TMDB", 502)
        return self.json({"resultater": res})


class RetView(_View):
    url = "/api/biograf/ret"
    name = "api:biograf:ret"

    async def post(self, request: web.Request) -> web.Response:
        try:
            obj = await request.json()
        except ValueError:
            return self.json_message("Ugyldig JSON", 400)
        tid = obj.get("titel") if isinstance(obj, dict) else None
        tmdb_id = obj.get("tmdbId")
        typ = obj.get("type")
        if not isinstance(tid, str) or (tmdb_id is not None and (not isinstance(tmdb_id, int) or typ not in ("movie", "tv", "collection"))):
            return self.json_message("Forkert indhold", 400)
        try:
            await self.bio.ret(tid, tmdb_id, typ)
        except KeyError:
            return self.json_message("Titlen findes ikke", 404)
        except TmdbFejl as err:
            return self.json_message(str(err), 400)
        return self.json({"ok": True, "etag": self.bio.etag()})


class DubletterView(_View):
    url = "/api/biograf/dubletter"
    name = "api:biograf:dubletter"

    async def get(self, request: web.Request) -> web.Response:
        return self.json({"grupper": await self.hass.async_add_executor_job(self.bio.dubletter),
                          "sti": self.bio.indst.get("sti"), "udeluk": self.bio.indst.get("udeluk") or []})


class GenrerView(_View):
    url = "/api/biograf/genrer"
    name = "api:biograf:genrer"

    async def post(self, request: web.Request) -> web.Response:
        try:
            obj = await request.json()
        except ValueError:
            return self.json_message("Ugyldig JSON", 400)
        tid = obj.get("titel") if isinstance(obj, dict) else None
        genrer = obj.get("genrer") if isinstance(obj, dict) else None
        if not isinstance(tid, str) or not isinstance(genrer, list) or not any(t["id"] == tid for t in self.bio.index["titler"]):
            return self.json_message("Forkert indhold", 400)
        await self.hass.async_add_executor_job(self.bio.saet_genrer, tid, genrer)
        return self.json({"ok": True, "etag": self.bio.etag()})


class FremgangView(_View):
    url = "/api/biograf/fremgang"
    name = "api:biograf:fremgang"

    async def get(self, request: web.Request) -> web.Response:
        return self.json(await self.hass.async_add_executor_job(self.bio.fremgang, request["hass_user"].id))

    async def post(self, request: web.Request) -> web.Response:
        try:
            obj = await request.json()
        except ValueError:
            return self.json_message("Ugyldig JSON", 400)
        poster = obj.get("poster") if isinstance(obj, dict) else None
        if not isinstance(poster, list) or len(poster) > 500:
            return self.json_message("Forkert indhold", 400)
        return self.json(await self.hass.async_add_executor_job(self.bio.saet_fremgang, request["hass_user"].id, poster))


class MigView(_View):
    url = "/api/biograf/mig"
    name = "api:biograf:mig"

    async def get(self, request: web.Request) -> web.Response:
        u = request["hass_user"]
        return self.json({"id": u.id, "navn": u.name, "admin": bool(u.is_admin)})


class LinkView(_View):
    """Home Assistants adresse udefra (egen ekstern adresse eller Nabu Casa), til del-linket."""

    url = "/api/biograf/link"
    name = "api:biograf:link"

    async def get(self, request: web.Request) -> web.Response:
        from homeassistant.helpers.network import NoURLAvailableError, get_url

        try:
            base = get_url(self.hass, allow_internal=False, allow_ip=False)
        except NoURLAvailableError:
            base = None
        return self.json({"url": base})


class AppRedirectView(HomeAssistantView):
    """Kort adresse: /biograf-start → appen."""

    url = "/biograf-start"
    name = "biograf:start"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        raise web.HTTPFound(f"{APP_URL}/index.html")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Sæt integrationen op."""
    data = hass.data.setdefault(DOMAIN, {})
    bio: Biograf | None = data.get("bio")
    if bio is None:
        bio = Biograf(hass, hass.config.path(STORAGE_DIR))
        await hass.async_add_executor_job(bio.load)
        data["bio"] = bio
        tv = tv_mod.TvStyring(hass, bio)
        data["tv"] = tv
        # HTTP-ruter kan ikke fjernes igen, så de registreres kun én gang pr. opstart.
        await hass.http.async_register_static_paths([StaticPathConfig(APP_URL, str(WWW), False)])
        for view in (BibliotekView(hass, bio), StatusView(hass, bio), IndstillingerView(hass, bio), ScanView(hass, bio),
                     AfspilView(hass, bio), VideoView(hass, bio), BilledeView(bio), ThumbView(hass, bio), SoegView(hass, bio),
                     RetView(hass, bio), GenrerView(hass, bio), DubletterView(hass, bio), FremgangView(hass, bio), MigView(hass, bio), LinkView(hass, bio), AppRedirectView(),
                     *tv_mod.views(hass, bio, tv, _View)):
            hass.http.register_view(view)

    frontend.async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title="Biograf",
        sidebar_icon="mdi:filmstrip",
        frontend_url_path=PANEL_URL_PATH,
        config={"url": f"{APP_URL}/index.html"},
        require_admin=False,
        update=True,
    )

    async def _start(_=None) -> None:
        hass.async_create_background_task(bio.opdater(), "biograf_opdater")

    if hass.state is CoreState.running:
        await _start()
    else:
        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _start))
    entry.async_on_unload(async_track_time_interval(hass, _start, timedelta(hours=SCAN_HVER_TIME)))
    entry.async_on_unload(data["tv"].start())
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Fjern sidepanelet."""
    frontend.async_remove_panel(hass, PANEL_URL_PATH)
    return True
