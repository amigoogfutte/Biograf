"""Gennemgår filmmappen på NAS'en og laver en oversigt over film og serier.

Ingen Home Assistant-afhængigheder her, så den kan testes for sig.

Regler:
- Mapperne lige under filmmappen er kategorier (Action, Danske Film, Serier …).
  Film der ligger direkte i filmmappen kommer i kategorien "Usorteret".
- En videofil direkte i en kategori er én film.
- En mappe i en kategori med én videofil er én film (navnet tages fra mappen, hvis filnavnet er rodet).
- En mappe med flere videofiler er en serie/samling med afsnit. Undermapper som "Sæson 2" bliver sæsoner.
"""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata

VIDEO_EXT = {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".wmv", ".mpg", ".mpeg", ".ts"}
SPRING_OVER = re.compile(r"^(\.|@|#recycle$|\$RECYCLE\.BIN$|System Volume Information$)", re.I)

# Kategorier hvor en mappe med flere filer næsten altid er en tv-serie
SERIE_KATEGORIER = re.compile(r"serie|kalend|jule", re.I)
AFSNIT_RE = re.compile(r"(afsnit|episode|ep\.?|del)\s*\d+|s\d{1,2}\s*e\d{1,3}|\b\d{1,3}\s*-\s+\S", re.I)
SAESON_RE = re.compile(r"(?:s[æa]son|saeson|season|s)\s*(\d{1,2})(?!\d)", re.I)


def _nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def _id(hemmelig: str, rel: str, prefix: str = "") -> str:
    return prefix + hashlib.sha1((hemmelig + "|" + rel).encode("utf-8")).hexdigest()[: 16 - len(prefix)]


# ---------------------------------------------------------------- navne

_STOEJ = [
    r"\[[^\]]*\]",
    r"\b(?:title|titel|playlist|track|chapter)\s*\d+\b",
    r"\b(?:disk|disc|dvd|cd|bd)\s*\d+\b",
    r"\bUPB\d+\b",
    r"\bV\d{1,2}\b",
    r"\b(?:720p|1080p|2160p|4k|x264|x265|h264|h265|hevc|bluray|brrip|webrip|web-dl|dvdrip|xvid|aac|ac3|dts)\b",
    r"\b(?:dansk tale|danish|dk)\b",
]
_STOEJ_RE = re.compile("|".join(_STOEJ), re.I)


def _store_bogstaver(n: str) -> str:
    """'THE HANGOVER' → 'The Hangover'. Navne med blandede bogstaver røres ikke."""
    bogst = [c for c in n if c.isalpha()]
    if bogst and sum(c.isupper() for c in bogst) / len(bogst) > 0.8 and len(bogst) > 3:
        return " ".join(w[:1].upper() + w[1:].lower() for w in n.split(" "))
    return n


def rens_navn(navn: str) -> str:
    """Pænt visningsnavn ud fra et fil- eller mappenavn."""
    n = _nfc(navn)
    base, ext = os.path.splitext(n)
    if ext.lower() in VIDEO_EXT:
        n = base
    if " " not in n and n.count(".") >= 2:
        n = n.replace(".", " ")
    n = n.replace("_", " ")
    n = _STOEJ_RE.sub(" ", n)
    n = re.sub(r"\s+", " ", n).strip(" -–.,")
    n = _store_bogstaver(n)
    return (n[:1].upper() + n[1:]) if n else navn


def soegenavn(navn: str) -> tuple[str, int | None]:
    """Det der søges efter i TMDB: uden årstal, afsnit, sæson osv. Returnerer (tekst, år)."""
    n = rens_navn(navn)
    aar = None
    m = re.search(r"\((19\d\d|20\d\d)\)|\b(19[3-9]\d|20[0-4]\d)\s*$", n)
    if m:
        aar = int(m.group(1) or m.group(2))
        n = (n[: m.start()] + n[m.end():]).strip()
    n = re.sub(r"\b(?:afsnit|episode|ep|del)\b\s*[\d\s\-–,&og]*", " ", n, flags=re.I)
    n = re.sub(r"\b(?:s[æa]son|saeson|season)\s*\d+", " ", n, flags=re.I)
    n = re.sub(r"\bs\d{1,2}\s*e\d{1,3}\b", " ", n, flags=re.I)
    n = re.sub(r"\([^)]*\)", " ", n)
    n = re.sub(r"\s\d{1,2}\s*-\s*\d{1,2}\s*$", " ", n)  # "Ice age 1 - 4"
    n = re.sub(r"\b(?:kigges efter|ikke sorteret|med fuld musik)\b", " ", n, flags=re.I)
    n = re.sub(r"\s+", " ", n).strip(" -–.,&")
    return n or rens_navn(navn), aar


def _naturlig(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _afsnit_nr(navn: str) -> int | None:
    for p in (r"(?:afsnit|episode|ep\.?)\s*(\d{1,3})", r"\be(\d{1,3})\b", r"^(\d{1,3})\s*-", r"(\d{1,3})\.\s*del\b"):
        m = re.search(p, navn, re.I)
        if m:
            return int(m.group(1))
    return None


def _saeson(tekst: str) -> int | None:
    m = SAESON_RE.search(tekst)
    if m and re.search(r"s[æa]son|saeson|season|\bs\d", tekst, re.I):
        return int(m.group(1))
    return None


# ---------------------------------------------------------------- scanning


def _videoer(mappe: str, udeluk: set[str]) -> list[tuple[str, os.stat_result]]:
    """Alle videofiler under en mappe (rekursivt), som (sti, stat)."""
    ud = []
    try:
        poster = list(os.scandir(mappe))
    except OSError:
        return ud
    for e in poster:
        navn = _nfc(e.name)
        if SPRING_OVER.match(navn) or navn.lower() in udeluk:
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                ud.extend(_videoer(e.path, udeluk))
            elif e.is_file() and os.path.splitext(navn)[1].lower() in VIDEO_EXT:
                ud.append((e.path, e.stat()))
        except OSError:
            continue
    return ud


def scan(rod: str, hemmelig: str, udeluk: list[str] | None = None) -> dict:
    """Returnerer {"titler": [...], "kategorier": [...], "filer": {fid: abs-sti}}."""
    ud_set = {u.strip().lower() for u in (udeluk or []) if u.strip()}
    titler: list[dict] = []
    filer: dict[str, str] = {}

    def fil(sti: str, st: os.stat_result, ekstra: dict | None = None) -> dict:
        rel = os.path.relpath(sti, rod).replace(os.sep, "/")
        fid = _id(hemmelig, rel)
        filer[fid] = sti
        d, navn = os.path.split(sti)
        thumb = os.path.join(d, ".thumb", os.path.basename(sti) + ".jpg")
        r = {"id": fid, "navn": rens_navn(navn), "fil": _nfc(navn), "str": st.st_size, "tid": int(st.st_mtime * 1000)}
        if os.path.exists(thumb):
            r["thumb"] = 1
        if ekstra:
            r.update(ekstra)
        return r

    def film(sti: str, st: os.stat_result, kat: str, navn: str | None = None) -> None:
        f = fil(sti, st)
        visning = navn or f["navn"]
        titler.append({"id": f["id"], "type": "film", "kategori": kat, "navn": visning,
                       "soeg": soegenavn(navn or os.path.basename(sti)), "tilfoejet": f["tid"], "filer": [f]})

    def samling(mappe: str, vids: list, kat: str, navn: str | None = None) -> None:
        rel = os.path.relpath(mappe, rod).replace(os.sep, "/") + ("|" + navn.lower() if navn else "")
        mappenavn = navn or _nfc(os.path.basename(mappe))
        eps = []
        for sti, st in vids:
            relinde = os.path.relpath(sti, mappe)
            dele = relinde.split(os.sep)
            s = None
            for d in dele[:-1]:
                s = _saeson(d) or s
            if s is None:
                s = _saeson(dele[-1])
            eps.append(fil(sti, st, {"saeson": s, "nr": _afsnit_nr(os.path.splitext(dele[-1])[0]), "undermappe": "/".join(_nfc(d) for d in dele[:-1])}))
        eps.sort(key=lambda e: (e.get("saeson") or 0, e.get("nr") if e.get("nr") is not None else 10_000, _naturlig(e["fil"])))
        serie = bool(SERIE_KATEGORIER.search(kat)) or sum(1 for e in eps if AFSNIT_RE.search(e["fil"]) or e.get("saeson")) >= max(2, len(eps) // 2)
        saeson_mappe = _saeson(mappenavn)
        titler.append({"id": _id(hemmelig, rel, "s"), "type": "serie" if serie else "samling", "kategori": kat,
                       "navn": rens_navn(mappenavn), "soeg": soegenavn(mappenavn), "saeson": saeson_mappe,
                       "tilfoejet": max(e["tid"] for e in eps), "filer": eps})

    kategorier: dict[str, int] = {}
    try:
        top = sorted(os.scandir(rod), key=lambda e: _naturlig(e.name))
    except OSError as err:
        raise FileNotFoundError(f"Kan ikke læse {rod}: {err}") from err

    for e in top:
        navn = _nfc(e.name)
        if SPRING_OVER.match(navn) or navn.lower() in ud_set:
            continue
        try:
            er_mappe = e.is_dir(follow_symlinks=False)
        except OSError:
            continue
        if not er_mappe:
            if os.path.splitext(navn)[1].lower() in VIDEO_EXT:
                film(e.path, e.stat(), "Usorteret")
            continue
        kat = navn
        try:
            indhold = sorted(os.scandir(e.path), key=lambda x: _naturlig(x.name))
        except OSError:
            continue
        loese: list[tuple[str, os.stat_result]] = []
        for u in indhold:
            un = _nfc(u.name)
            if SPRING_OVER.match(un) or un.lower() in ud_set:
                continue
            try:
                if u.is_dir(follow_symlinks=False):
                    vids = _videoer(u.path, ud_set)
                    if len(vids) == 1:
                        fn = os.path.basename(vids[0][0])
                        # rodet filnavn (fx MINIONS_UPB4_Playlist_331) → brug mappens navn
                        rodet = bool(re.search(r"_|title\s*\d|playlist|disk|disc|\bupb", fn, re.I)) or len(rens_navn(fn)) < 3
                        film(vids[0][0], vids[0][1], kat, rens_navn(un) if rodet else None)
                    elif vids:
                        samling(u.path, vids, kat)
                elif u.is_file() and os.path.splitext(un)[1].lower() in VIDEO_EXT:
                    loese.append((u.path, u.stat()))
            except OSError:
                continue
        # Løse filer med samme navn (fx "Fannys fødder_Title5", "_Title6" …) samles som én titel med flere dele
        grupper: dict[str, list] = {}
        for sti, st in loese:
            grupper.setdefault(soegenavn(os.path.basename(sti))[0].lower(), []).append((sti, st))
        for gruppe in grupper.values():
            if len(gruppe) == 1:
                film(gruppe[0][0], gruppe[0][1], kat)
            else:
                samling(os.path.dirname(gruppe[0][0]), gruppe, kat, soegenavn(os.path.basename(gruppe[0][0]))[0])
        n = sum(1 for t in titler if t["kategori"] == kat)
        if n:
            kategorier[kat] = n
    if any(t["kategori"] == "Usorteret" for t in titler):
        kategorier["Usorteret"] = sum(1 for t in titler if t["kategori"] == "Usorteret")

    return {"titler": titler, "kategorier": [{"navn": k, "antal": v} for k, v in kategorier.items()], "filer": filer}
