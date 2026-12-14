# Webkamery Rokytnice nad Jizerou

Stránka: https://dynomit51.github.io/rokytnice-webkamery/

- `index.html` – webkamery, zimní mapa Mapy.com s teplotami, pohled „Hora“ a tabulka (model Open-Meteo + naměřené hodnoty)
- `scrape.py` – čte naměřené teploty: OCR z kamer Dolní náměstí a Hydronet (Lysá hora), web Nahoru Resortu, stanice ČHMÚ (Dvoračky, Harrachov, …) → `teploty.json`
- `.github/workflows/teploty.yml` – spouští `scrape.py` cca každých 10 minut

Obrazy kamer patří jejich provozovatelům. Mapové podklady © Seznam.cz a.s. a další. Data ČHMÚ: opendata.chmi.cz.
