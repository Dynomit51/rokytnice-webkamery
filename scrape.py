"""Stáhne naměřené teploty pro Rokytnici nad Jizerou a uloží je do teploty.json.

Zdroje:
  - kamera Dolní náměstí (rokytnice.com) - teplota vpálená do snímku, čte se přes OCR
  - kamery Hydronet (Lysá hora, Vrbatova bouda, Kamenec, Rejdice, Kořenov, Jizerka) - OCR
  - web Sportovního areálu Harrachov (skiareal.com) - Harrachov a Čertova hora
  - web Nahoru Resortu - stav sjezdovek a lanovek (jejich teplota se neaktualizuje, nepoužívá se)
  - stanice ČHMÚ (otevřená data opendata.chmi.cz, 10minutová data) - teplota, u Dvoraček i sníh

Spouští ho GitHub Actions (viz .github/workflows/teploty.yml).
"""
import html
import io
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import requests
from PIL import Image, ImageOps
import pytesseract

UA = {"User-Agent": "Mozilla/5.0 (rokytno-webkamery; github actions)"}
TEMP_RE = re.compile(r"Teplota\s*[:;.,]?\s*([-−–]?\s*\d{0,2}\s*[.,]\s*\d)")  # Hydronet píše 0.3 jako ".3"
OUT = "teploty.json"


def num(s):
    s = s.replace("−", "-").replace("–", "-").replace(",", ".").replace(" ", "")
    v = float(s)
    if not -45 <= v <= 45:
        raise ValueError(f"nesmyslná hodnota {v}")
    return v


def get_image(url):
    r = requests.get(url, headers=UA, timeout=30)
    r.raise_for_status()
    return Image.open(io.BytesIO(r.content)).convert("L")


def ocr_temp(img, box, scale):
    """box = (x0, y0, x1, y1) jako podíl šířky/výšky snímku; bílý text na tmavém pozadí."""
    w, h = img.size
    crop = img.crop((int(w * box[0]), int(h * box[1]), int(w * box[2]), int(h * box[3])))
    crop = crop.resize((crop.width * scale, crop.height * scale), Image.LANCZOS)
    bw = crop.point(lambda p: 255 if p > 150 else 0)  # jen světlý text
    bw = ImageOps.invert(bw)  # černý text na bílém pro Tesseract
    txt = pytesseract.image_to_string(bw, config="--psm 6")
    m = TEMP_RE.search(txt)
    if not m:
        raise ValueError(f"teplota nenalezena v OCR textu: {txt.strip()!r}")
    return num(m.group(1))


def src_dolni():
    img = get_image("https://www.rokytnice.com/webcams/rokytnice2/image.jpg")
    return ocr_temp(img, (0.85, 0.85, 0.995, 0.91), 2)


def hydronet(*cams):
    """Teplota z kamery Hydronet (text vpravo nahoře); zkusí kamery v pořadí."""
    def fn():
        err = None
        for cam in cams:
            try:
                img = get_image(f"https://www.hydronet.cz/{cam}/now.jpg")
                return ocr_temp(img, (0.78, 0.0, 1.0, 0.12), 3)
            except Exception as e:  # zkusí další kameru
                err = e
        raise err
    return fn


_harr = {}


def harrachov(label):
    """Teplota z webu Sportovního areálu Harrachov (stažen jednou za běh)."""
    def fn():
        if "t" not in _harr:
            r = requests.get("https://skiareal.com/en/summer", headers=UA, timeout=30)
            r.raise_for_status()
            t = re.sub(r"<script[\s\S]*?</script>", " ", r.text)
            t = html.unescape(re.sub(r"<[^>]+>", " ", t))
            _harr["t"] = re.sub(r"\s+", " ", t)
        m = re.search(r"Temperature " + label + r"\s*([-−]?\d+(?:[.,]\d+)?)\s*°", _harr["t"])
        if not m:
            raise ValueError("teplota " + label + " na webu nenalezena")
        return num(m.group(1))
    return fn


def src_nahoru():
    r = requests.get("https://rokytnice.nhr.cz/slopeschairlifts", headers=UA, timeout=30)
    r.raise_for_status()
    m = re.search(r'weather-widget-tiny-value">\s*([-−]?\d+(?:[.,]\d+)?)\s*°C', r.text)
    if not m:
        raise ValueError("teplota na webu nenalezena")
    return num(m.group(1))


def slopes():
    """Stav sjezdovek a lanovek z webu Nahoru Resortu (tabulky, stav je obrázek s title)."""
    r = requests.get("https://rokytnice.nhr.cz/slopeschairlifts", headers=UA, timeout=30)
    r.raise_for_status()
    OPEN = ("otevřen", "v provozu", "open", "in operation")
    CLOSED = ("zavřen", "mimo provoz", "closed", "out of operation")
    sj, lan = [], []
    for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", r.text, re.I):
        st = None
        for t in re.findall(r'<img[^>]*(?:title|alt)="([^"]*)"', row, re.I):
            tl = t.lower()
            if any(k in tl for k in CLOSED):
                st = False
            elif any(k in tl for k in OPEN):
                st = True
        if st is None:
            continue
        cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                 for c in re.findall(r"<t[dh][^>]*>([\s\S]*?)</t[dh]>", row, re.I)]
        cells = [c for c in cells if c]
        if len(cells) < 2:
            continue
        item = {"id": cells[0], "n": cells[1], "open": st}
        (lan if re.match(r"^[A-Z]\d", cells[0]) else sj).append(item)
    if not sj and not lan:
        raise ValueError("tabulky sjezdovek nenalezeny")
    out = {"sjezdovky": sj, "lanovky": lan, "url": "https://rokytnice.nhr.cz/slopeschairlifts"}
    m = re.search(r"(\d{1,3})\s*cm", re.sub(r"<[^>]+>", " ", r.text))
    if m:
        out["snih_cm"] = int(m.group(1))
    return out


def restaurace():
    """Restaurace, hospody, bary a kavárny v okolí Rokytnice z OpenStreetMap (Overpass API).
    Stahuje se jen jednou za 24 h do restaurace.json (data © přispěvatelé OpenStreetMap, ODbL)."""
    import os
    path = "restaurace.json"
    try:
        with open(path, encoding="utf-8") as f:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(json.load(f)["updated"])
        if age < timedelta(hours=24):
            return "aktuální"
    except Exception:
        pass
    # podniky jen v okolí skiareálu Nahoru Resort (Horní Domky – Lysá hora – Dvoračky), ne celé Krkonoše
    FB = "50.733,15.468,50.757,15.522"
    q = ('[out:json][timeout:60];'
         f'(nwr["amenity"~"^(restaurant|pub|bar|cafe|fast_food|biergarten)$"]["name"]({FB});'
         f'nwr["tourism"="alpine_hut"]["name"]({FB}););'
         'out center tags;'
         'way["aerialway"~"^(chair_lift|drag_lift|t-bar|j-bar|platter|rope_tow|magic_carpet|gondola|mixed_lift)$"](50.700,15.400,50.775,15.530);'
         'out geom tags;')
    # overpass-api.de od 6/2026 odmítá (HTTP 406) obecné a "prohlížečové" User-Agenty –
    # chce popisný název aplikace, Referer a obecné Accept.
    r = requests.post("https://overpass-api.de/api/interpreter", data={"data": q},
                      headers={"User-Agent": "rokytnice-webkamery/1.0 (+https://github.com/Dynomit51/rokytnice-webkamery)",
                               "Referer": "https://dynomit51.github.io/rokytnice-webkamery/",
                               "Accept": "*/*"}, timeout=90)
    r.raise_for_status()
    items, lifts = [], []
    for el in r.json().get("elements", []):
        t = el.get("tags", {})
        if t.get("aerialway"):   # lanovky a vleky – čára z bodů
            g = el.get("geometry") or []
            if len(g) >= 2:
                lifts.append({"n": t.get("name") or t.get("ref") or "", "typ": t["aerialway"],
                              "pts": [[round(p["lat"], 5), round(p["lon"], 5)] for p in g]})
            continue
        lat = el.get("lat", el.get("center", {}).get("lat"))
        lon = el.get("lon", el.get("center", {}).get("lon"))
        if lat is None or not t.get("name"):
            continue
        items.append({
            "n": t["name"], "typ": t.get("amenity") or ("bouda" if t.get("tourism") == "alpine_hut" else None), "lat": round(lat, 5), "lon": round(lon, 5),
            "oh": t.get("opening_hours"), "tel": t.get("phone") or t.get("contact:phone"),
            "web": t.get("website") or t.get("contact:website"), "kuch": t.get("cuisine"),
            "adr": " ".join(x for x in (t.get("addr:street") or t.get("addr:place"), t.get("addr:housenumber") or t.get("addr:conscriptionnumber")) if x) or None,
        })
    if not items:
        raise ValueError("Overpass nevrátil žádné podniky")
    items.sort(key=lambda x: x["n"].lower())
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "items": items, "lifts": lifts}, f, ensure_ascii=False, indent=1)
    return f"{len(items)} podniků, {len(lifts)} lanovek a vleků"


def skola():
    """Ceník lyžařské školy Nahoru Resortu – první tabulka na rokytnice.nhr.cz/skola."""
    r = requests.get("https://rokytnice.nhr.cz/skola", headers=UA, timeout=30)
    r.raise_for_status()
    m = re.search(r"<table[^>]*>([\s\S]*?)</table>", r.text, re.I)
    if not m:
        raise ValueError("tabulka ceníku nenalezena")
    cell = lambda c: re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
    rows = []
    for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", m.group(1), re.I):
        cells = [cell(c) for c in re.findall(r"<t[dh][^>]*>([\s\S]*?)</t[dh]>", row, re.I)]
        if any(cells):
            rows.append(cells)
    if len(rows) < 2:
        raise ValueError("ceník je prázdný")
    return {"head": rows[0], "rows": rows[1:], "url": "https://rokytnice.nhr.cz/skola"}


CHMI_URL = "https://opendata.chmi.cz/meteorology/climate/now/data/10m-{wsi}-{d}.json"
CHMI = [  # id, WSI, název, výška, lat, lon (metadata ČHMÚ)
    ("chmi-dvor", "0-203-0-10501021001", "Dvoračky (ČHMÚ)", 1115, 50.748172, 15.514525),
    ("chmi-harr", "0-203-0-11606", "Harrachov (ČHMÚ)", 675, 50.781746, 15.420036),
    ("chmi-desna", "0-203-0-11605", "Desná, Souš (ČHMÚ)", 772, 50.789354, 15.319286),
    ("chmi-prich", "0-203-0-10501066001", "Příchovice (ČHMÚ)", 830, 50.74645, 15.35358),
    ("chmi-jiz", "0-203-0-11559", "Kořenov, Jizerka (ČHMÚ)", 858, 50.819878, 15.344272),
    ("chmi-labska", "0-203-0-11640", "Labská bouda (ČHMÚ)", 1320, 50.769883, 15.544927),
    ("chmi-lucni", "0-203-0-11633", "Luční bouda (ČHMÚ)", 1413, 50.735318, 15.697859),
    ("chmi-richtr", "0-203-0-10102002001", "Richtrovy boudy (ČHMÚ)", 1222, 50.712041, 15.692463),
]


_wind = {}


def chmi_station(wsi):
    """Vrátí (teplota, čas ISO, sníh cm nebo None) z posledních 10min dat ČHMÚ."""
    now = datetime.now(timezone.utc)
    for back in (0, 1):  # soubory jsou podle data UTC; krátce po půlnoci zkusí i včerejší
        d = (now - timedelta(days=back)).strftime("%Y%m%d")
        r = requests.get(CHMI_URL.format(wsi=wsi, d=d), headers=UA, timeout=30)
        if r.status_code != 200:
            continue
        rows = r.json().get("data", {}).get("data", {}).get("values", [])
        t = [v for v in rows if v[1] == "T" and v[3] not in (None, "")]
        if not t:
            continue
        snow = [v for v in rows if v[1] == "SCEa" and v[3] not in (None, "")]
        last = t[-1]
        # vítr, pokud ho stanice publikuje (F = průměrná rychlost m/s, Fmax = náraz, D = směr)
        wind = {}
        for el, key in (("F", "v"), ("Fmax", "g"), ("D", "d")):
            w = [v for v in rows if v[1] == el and v[3] not in (None, "")]
            if w:
                wind[key] = float(w[-1][3])
        _wind[wsi] = wind
        return float(last[3]), last[2].replace("Z", "+00:00"), (float(snow[-1][3]) if snow else None)
    raise ValueError("žádná data T")


HIST_IDS = {"chmi-dvor", "chmi-harr", "chmi-labska"}  # stanice, u kterých se ukládá průběh za 24 h


def chmi_hist(wsi):
    """Průběh teploty za posledních 24 h (po 30 min) z 10min dat ČHMÚ – dnešní i včerejší soubor."""
    now = datetime.now(timezone.utc)
    pts = {}
    for back in (1, 0):
        d = (now - timedelta(days=back)).strftime("%Y%m%d")
        r = requests.get(CHMI_URL.format(wsi=wsi, d=d), headers=UA, timeout=30)
        if r.status_code != 200:
            continue
        for v in r.json().get("data", {}).get("data", {}).get("values", []):
            if v[1] == "T" and v[3] not in (None, "") and v[2][14:16] in ("00", "30"):
                pts[v[2]] = float(v[3])
    lim = (now - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M")
    return [[k[:16], pts[k]] for k in sorted(pts) if k[:16] >= lim]


# id, název, výška, lat, lon, přibližná poloha?, zdroj, funkce
SOURCES = [
    ("dolni", "Rokytnice – Dolní náměstí", 536, 50.72905, 15.45053, False, "kamera rokytnice.com", src_dolni),
    ("lysa", "Lysá hora (Hydronet)", 1294, 50.7525, 15.5070, True, "kamera hydronet.cz",
     hydronet("lysa-jih", "lysa-zapad", "lysa-vychod", "lysa-sever")),
    ("harr-dole", "Harrachov – areál", 667, 50.7735, 15.4268, True, "web skiareal.com", harrachov("Harrachov")),
    ("certova", "Čertova hora", 1020, 50.76173, 15.43048, False, "web skiareal.com", harrachov("Čertova hora")),
    ("hyd-vrbata", "Vrbatova bouda", 1392, 50.75142, 15.54882, False, "kamera hydronet.cz", hydronet("vrbata")),
    ("hyd-kamenec", "Kamenec (Jablonec n. J.)", 494, 50.69960, 15.42327, True, "kamera hydronet.cz", hydronet("kokrhac")),
    ("hyd-rejdice", "Rejdice", 787, 50.73514, 15.36871, True, "kamera hydronet.cz", hydronet("rejdice")),
    ("hyd-korenov", "Kořenov", 742, 50.75926, 15.36532, True, "kamera hydronet.cz", hydronet("korenov")),
    ("hyd-jizerka", "Jizerka (osada)", 861, 50.81848, 15.34548, True, "kamera hydronet.cz", hydronet("bukovec")),
]


# Záloha modelu Open-Meteo pro body na stránce (když se prohlížeči nepodaří API načíst,
# např. při limitu požadavků ze sdílené IP mobilního operátora).
MODEL_LOCS = {  # id: (lat, lon, výška) – stejné jako LOCS v index.html
    "dolni": (50.72905, 15.45053, 536), "centrum": (50.73047, 15.47248, 599),
    "rokytno": (50.72843, 15.48077, 626), "hdD": (50.73687, 15.47719, 640),
    "studD": (50.73786, 15.44185, 674), "svad": (50.74461, 15.49685, 896),
    "hdM": (50.74595, 15.48937, 901), "studH": (50.7501, 15.4408, 933),
    "dvor": (50.74742, 15.51200, 1126), "lysa": (50.75314, 15.50714, 1315),
}


def model_temps():
    ks = list(MODEL_LOCS)
    q = {
        "current": "temperature_2m,wind_speed_10m,wind_gusts_10m,wind_direction_10m", "wind_speed_unit": "ms", "timezone": "GMT",
        "latitude": ",".join(str(MODEL_LOCS[k][0]) for k in ks),
        "longitude": ",".join(str(MODEL_LOCS[k][1]) for k in ks),
        "elevation": ",".join(str(MODEL_LOCS[k][2]) for k in ks),
    }
    r = requests.get("https://api.open-meteo.com/v1/forecast", params=q, headers=UA, timeout=30)
    r.raise_for_status()
    j = r.json()
    if not isinstance(j, list):
        j = [j]
    li = ks.index("lysa")
    c = j[li]["current"]
    return {"time": j[0]["current"]["time"], "t": {k: j[i]["current"]["temperature_2m"] for i, k in enumerate(ks)},
            "wind_lysa": {"v": c.get("wind_speed_10m"), "g": c.get("wind_gusts_10m"), "d": c.get("wind_direction_10m")}}


OCR_MAX_DIFF = 5.0   # °C – víc už je spíš chyba OCR než skutečná odchylka (počítá i s inverzí)
OCR_MAX_KM = 15      # porovnává se jen se stanicí ČHMÚ do této vzdálenosti
LAPSE = 0.0065       # °C/m – přepočet na výšku


def _km(a, b):
    import math
    dy = (a["lat"] - b["lat"]) * 111.2
    dx = (a["lon"] - b["lon"]) * 111.2 * math.cos(math.radians(a["lat"]))
    return math.hypot(dx, dy)


def ocr_check(m, ref):
    """Vrátí None, je-li hodnota z kamery věrohodná, jinak text chyby.
    Porovná ji s nejbližší stanicí ČHMÚ přepočtenou na výšku místa."""
    if m.get("t") is None or not ref:
        return None
    n = min(ref, key=lambda r: _km(m, r))
    if _km(m, n) > OCR_MAX_KM:
        return None
    exp = n["t"] - LAPSE * (m["e"] - n["e"])
    if abs(m["t"] - exp) > OCR_MAX_DIFF:
        return f"nevěrohodná hodnota z OCR {m['t']} °C ({n['name']} přepočteno {exp:.1f} °C)"
    return None


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            old_full = json.load(f)
        old = {m["id"]: m for m in old_full.get("measured", [])}
    except Exception:
        old_full, old = {}, {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    lim24 = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M")

    def one_src(item):
        sid, name, elev, lat, lon, approx, src, fn = item
        rec = {"id": sid, "name": name, "e": elev, "lat": lat, "lon": lon, "approx": approx, "src": src}
        try:
            rec["t"] = fn()
            rec["time"] = now
            print(f"OK   {sid}: {rec['t']} °C")
        except Exception as e:
            print(f"CHYBA {sid}: {e}", file=sys.stderr)
            prev = old.get(sid, {})
            rec["t"] = prev.get("t")          # ponechá poslední dobrou hodnotu
            rec["time"] = prev.get("time")    # i s jejím časem, stránka pozná stáří
            rec["err"] = str(e)[:200]
        # průběh za posledních 24 h (kamery a weby historii nemají, skládá se z jednotlivých běhů)
        hist = [p for p in old.get(sid, {}).get("hist", []) if p[0] >= lim24]
        if "err" not in rec:
            hist.append([now[:16], rec["t"]])
        rec["hist"] = hist
        return rec

    def one_chmi(item):
        sid, wsi, name, elev, lat, lon = item
        rec = {"id": sid, "name": name, "e": elev, "lat": lat, "lon": lon, "src": "ČHMÚ " + wsi}
        try:
            rec["t"], rec["time"], snow = chmi_station(wsi)
            if snow is not None:
                rec["snow"] = snow
            if _wind.get(wsi):
                rec["wind"] = _wind[wsi]
            if sid in HIST_IDS:
                try:
                    rec["hist"] = chmi_hist(wsi)
                except Exception as e:
                    print(f"CHYBA {sid} průběh: {e}", file=sys.stderr)
            print(f"OK   {sid}: {rec['t']} °C")
        except Exception as e:
            print(f"CHYBA {sid}: {e}", file=sys.stderr)
            prev = old.get(sid, {})
            rec["t"], rec["time"], rec["err"] = prev.get("t"), prev.get("time"), str(e)[:200]
        return rec

    # zdroje se stahují souběžně (pořadí ve výsledku zůstává)
    with ThreadPoolExecutor(max_workers=8) as ex:
        f_model = ex.submit(model_temps)
        f_slopes = ex.submit(slopes)
        f_rest = ex.submit(restaurace)
        f_skola = ex.submit(skola)
        out = list(ex.map(one_src, SOURCES)) + list(ex.map(one_chmi, CHMI))
    # pojistka proti chybně přečteným číslům z kamer (OCR): porovnání s nejbližší stanicí ČHMÚ
    ref = [m for m in out if m["src"].startswith("ČHMÚ") and "err" not in m and m.get("t") is not None]
    for m in out:
        if not m["src"].startswith("kamera") or "err" in m:
            continue
        bad = ocr_check(m, ref)
        if bad:
            print(f"CHYBA {m['id']}: {bad}", file=sys.stderr)
            prev = old.get(m["id"], {})
            ok_prev = prev.get("t") is not None and ocr_check({**m, "t": prev["t"]}, ref) is None
            m["t"], m["time"] = (prev.get("t"), prev.get("time")) if ok_prev else (None, None)
            m["err"] = bad[:200]
            m["hist"] = [p for p in m["hist"] if p[0] != now[:16]]
    data = {"updated": now, "measured": out}
    try:
        data["model"] = f_model.result()
        print("OK   model Open-Meteo")
    except Exception as e:
        print(f"CHYBA model: {e}", file=sys.stderr)
    try:
        data["skiareal"] = {**f_slopes.result(), "time": now}
        print("OK   sjezdovky")
    except Exception as e:
        print(f"CHYBA sjezdovky: {e}", file=sys.stderr)
    try:
        data["skola"] = {**f_skola.result(), "time": now}
        print("OK   ceník školy")
    except Exception as e:
        print(f"CHYBA ceník školy: {e}", file=sys.stderr)
        if old_full.get("skola"):
            data["skola"] = old_full["skola"]   # ponechá poslední stažený ceník
    try:
        print("OK   restaurace:", f_rest.result())
    except Exception as e:
        print(f"CHYBA restaurace: {e}", file=sys.stderr)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    archive(now, out)


def archive(now, out):
    """Trvalý archiv: každý běh přidá řádky do historie/RRRR-MM.csv (čas UTC;id;teplota)."""
    import os
    os.makedirs("historie", exist_ok=True)
    path = f"historie/{now[:7]}.csv"
    new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8") as f:
        if new:
            f.write("cas_utc;id;nazev;vyska_m;teplota_c;cas_mereni_utc\n")
        for m in out:
            if m.get("t") is None or m.get("err"):
                continue
            f.write(f"{now[:16]};{m['id']};{m['name']};{m.get('e') or ''};{m['t']};{(m.get('time') or '')[:16]}\n")


if __name__ == "__main__":
    main()
