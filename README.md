# Biograf

Film og serier fra NAS'en – med covers, beskrivelser og afspilning på telefon og PC, hjemme og ude.

- **Oversigt med covers, sorteret efter genre** fra TMDB (Action, Komedie, Familie …) – ikke efter mapperne på NAS'en. Det, der ikke kan findes, ligger under **❓ Uden genre**, hvor du selv kan give det genrer med 🏷️. Rækker med *Fortsæt med at se* og *Nyligt tilføjet*.
- **Beskrivelser fra TMDB**: handling (på dansk når den findes), år, genre, spilletid, bedømmelse, instruktør og skuespillere. Kender TMDB ikke filmen, bruges NAS'ens eget billede.
- **Serier og julekalendere**: mapper med flere filer bliver til serier med afsnitsliste og sæsoner. Løse filer med samme navn (fx `_Title5`, `_Title6`) samles.
- **✎ Ret**: vælg selv den rigtige film i TMDB, hvis den automatiske gæt var forkert.
- **Afspilning direkte i appen** (MP4). Formater browseren ikke kan afspille, kan åbnes i VLC.
- **Fortsæt hvor du slap** – pr. bruger. Hver person logger ind med sin egen Home Assistant-bruger. Næste afsnit starter automatisk.
- **📺 Send til TV**: afspil på en Chromecast via Home Assistant – telefonen bliver fjernbetjening, og næste afsnit starter af sig selv.
- **Søg** i titler, skuespillere og instruktører.

NAS'en gennemgås ved opstart og hver 6. time.

## Installation

1. Tilføj NAS'en i Home Assistant: **Indstillinger → System → Lager → Tilføj netværkslager**
   - Navn: `film` · Anvendelse: **Medier** · Server: NAS'ens IP · Protokol: **Samba/Windows (CIFS)** · Fjerndeling: `r12`
   - Filmene ligger så i `/media/film/Film`.
2. Markedsplads → ⋮ → **Brugerdefinerede repositories** → tilføj `https://github.com/amigoogfutte/Biograf` som type **Integration**.
3. Installer **Biograf** og genstart Home Assistant.
4. Indstillinger → Enheder og tjenester → **Tilføj integration** → *Biograf*.
5. Åbn Biograf → ⚙️ → indsæt din TMDB-nøgle (gratis fra themoviedb.org → Indstillinger → API).

Appen findes i sidemenuen under **Biograf** og på `https://<din-home-assistant>/biograf-start`.
På iPhone: åbn adressen i Safari → Del → **Føj til hjemmeskærm**.

Data ligger i `/config/biograf/` (covers, TMDB-oplysninger og hvor langt hver bruger er nået).

Denne app bruger TMDB's API, men er ikke godkendt eller certificeret af TMDB.
