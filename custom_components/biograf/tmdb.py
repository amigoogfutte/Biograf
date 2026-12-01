"""Henter beskrivelser og covers fra The Movie Database (themoviedb.org)."""

from __future__ import annotations

import asyncio
import logging

import aiohttp

_LOGGER = logging.getLogger(__name__)
API = "https://api.themoviedb.org/3"
BILLED = "https://image.tmdb.org/t/p/"


class TmdbFejl(Exception):
    """Fejl fra TMDB (fx forkert nøgle)."""


class Tmdb:
    def __init__(self, session: aiohttp.ClientSession, noegle: str) -> None:
        self.s = session
        self.noegle = (noegle or "").strip()

    async def _get(self, sti: str, **params) -> dict:
        headers = {"Accept": "application/json"}
        if len(self.noegle) > 40:  # "API Read Access Token" (lang) bruges som Bearer
            headers["Authorization"] = "Bearer " + self.noegle
        else:
            params["api_key"] = self.noegle
        for forsoeg in range(4):
            async with self.s.get(API + sti, params={k: v for k, v in params.items() if v is not None}, headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 429:
                    await asyncio.sleep(2 + forsoeg * 2)
                    continue
                if r.status == 401:
                    raise TmdbFejl("TMDB-nøglen er ikke gyldig")
                if r.status == 404:
                    return {}
                r.raise_for_status()
                return await r.json()
        raise TmdbFejl("TMDB svarer ikke (for mange kald)")

    _genre_navne: dict[int, str] | None = None

    async def genre_navne(self) -> dict[int, str]:
        if Tmdb._genre_navne is None:
            navne: dict[int, str] = {}
            for typ in ("movie", "tv"):
                j = await self._get(f"/genre/{typ}/list", language="da-DK")
                for g in j.get("genres") or []:
                    navne.setdefault(g["id"], g["name"])
            Tmdb._genre_navne = navne
        return Tmdb._genre_navne

    async def test(self) -> bool:
        await self._get("/configuration")
        return True

    async def soeg(self, tekst: str, typ: str, aar: int | None = None) -> list[dict]:
        """typ: movie, tv eller collection. Returnerer korte resultater."""
        params = {"query": tekst, "language": "da-DK", "include_adult": "false"}
        if aar and typ == "movie":
            params["year"] = aar
        if aar and typ == "tv":
            params["first_air_date_year"] = aar
        j = await self._get(f"/search/{typ}", **params)
        res = j.get("results") or []
        if not res and aar:
            return await self.soeg(tekst, typ, None)
        ud = []
        for r in res[:12]:
            dato = r.get("release_date") or r.get("first_air_date") or ""
            ud.append({"id": r.get("id"), "type": typ, "titel": r.get("title") or r.get("name") or "",
                       "org": r.get("original_title") or r.get("original_name") or "",
                       "aar": int(dato[:4]) if dato[:4].isdigit() else None,
                       "poster": (BILLED + "w154" + r["poster_path"]) if r.get("poster_path") else None,
                       "pop": r.get("popularity") or 0})
        return ud

    async def detaljer(self, tmdb_id: int, typ: str) -> dict:
        """Samler de oplysninger appen viser. poster/baggrund er TMDB-stier (hentes bagefter)."""
        if typ == "collection":
            j = await self._get(f"/collection/{tmdb_id}", language="da-DK")
            if not j:
                return {}
            dele = sorted(j.get("parts") or [], key=lambda p: p.get("release_date") or "9999")
            handling = j.get("overview") or ""
            if not handling:
                handling = (await self._get(f"/collection/{tmdb_id}", language="en-US")).get("overview") or ""
            aar = [int(p["release_date"][:4]) for p in dele if (p.get("release_date") or "")[:4].isdigit()]
            navne = await self.genre_navne()
            taelling: dict[str, int] = {}
            for p in dele:
                for gid in p.get("genre_ids") or []:
                    if gid in navne:
                        taelling[navne[gid]] = taelling.get(navne[gid], 0) + 1
            genrer = [g for g, n in sorted(taelling.items(), key=lambda x: -x[1]) if n * 2 >= len(dele) or n == max(taelling.values())][:4]
            return {"tmdb": {"id": tmdb_id, "type": typ}, "titel": j.get("name") or "", "handling": handling,
                    "aar": min(aar) if aar else None, "aarTil": max(aar) if len(aar) > 1 else None,
                    "poster_sti": j.get("poster_path"), "baggrund_sti": j.get("backdrop_path"),
                    "dele": [p.get("title") for p in dele if p.get("title")], "genrer": genrer}
        j = await self._get(f"/{typ}/{tmdb_id}", language="da-DK", append_to_response="credits")
        if not j:
            return {}
        handling = j.get("overview") or ""
        if not handling:
            handling = (await self._get(f"/{typ}/{tmdb_id}", language="en-US")).get("overview") or ""
        dato = j.get("release_date") or j.get("first_air_date") or ""
        credits = j.get("credits") or {}
        if typ == "movie":
            tid = j.get("runtime")
            folk = [c.get("name") for c in credits.get("crew") or [] if c.get("job") == "Director"]
        else:
            rt = j.get("episode_run_time") or []
            tid = rt[0] if rt else None
            folk = [c.get("name") for c in j.get("created_by") or []]
        return {
            "tmdb": {"id": tmdb_id, "type": typ},
            "titel": j.get("title") or j.get("name") or "",
            "org": j.get("original_title") or j.get("original_name") or "",
            "aar": int(dato[:4]) if dato[:4].isdigit() else None,
            "handling": handling,
            "genrer": [g.get("name") for g in j.get("genres") or [] if g.get("name")],
            "tid": tid,
            "score": round(j["vote_average"], 1) if j.get("vote_average") else None,
            "instruktoer": folk[:3],
            "skuespillere": [c.get("name") for c in (credits.get("cast") or [])[:8] if c.get("name")],
            "saesoner": j.get("number_of_seasons"),
            "poster_sti": j.get("poster_path"),
            "baggrund_sti": j.get("backdrop_path"),
        }

    async def billede(self, tmdb_sti: str, stoerrelse: str) -> bytes | None:
        async with self.s.get(BILLED + stoerrelse + tmdb_sti, timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status != 200:
                return None
            return await r.read()
