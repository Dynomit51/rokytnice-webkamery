"""Stáhne naměřené teploty pro Rokytnici nad Jizerou a uloží je do teploty.json.

Zdroje:
  - kamera Dolní náměstí (rokytnice.com) - teplota vpálená do snímku, čte se přes OCR
  - kamery Hydronet (Lysá hora, Vrbatova bouda, Kamenec, Rejdice, Kořenov, Jizerka) - OCR
  - web Sportovního areálu Harrachov (skiareal.com) - Harrachov a Čertova hora
  - web Nahoru Resortu - teplota přímo v HTML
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
        return float(last[3]), last[2].replace("Z", "+00:00"), (float(snow[-1][3]) if snow else None)
    raise ValueError("žádná data T")


# id, název, výška, lat, lon, přibližná poloha?, zdroj, funkce
SOURCES = [
    ("dolni", "Rokytnice – Dolní náměstí", 536, 50.72905, 15.45053, False, "kamera rokytnice.com", src_dolni),
    ("lysa", "Lysá hora (Hydronet)", 1294, 50.7525, 15.5070, True, "kamera hydronet.cz",
     hydronet("lysa-jih", "lysa-zapad", "lysa-vychod", "lysa-sever")),
    ("nahoru", "Nahoru Resort (místo neuvedeno)", None, None, None, True, "web rokytnice.nhr.cz", src_nahoru),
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
        "current": "temperature_2m", "timezone": "GMT",
        "latitude": ",".join(str(MODEL_LOCS[k][0]) for k in ks),
        "longitude": ",".join(str(MODEL_LOCS[k][1]) for k in ks),
        "elevation": ",".join(str(MODEL_LOCS[k][2]) for k in ks),
    }
    r = requests.get("https://api.open-meteo.com/v1/forecast", params=q, headers=UA, timeout=30)
    r.raise_for_status()
    j = r.json()
    if not isinstance(j, list):
        j = [j]
    return {"time": j[0]["current"]["time"], "t": {k: j[i]["current"]["temperature_2m"] for i, k in enumerate(ks)}}


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            old = {m["id"]: m for m in json.load(f).get("measured", [])}
    except Exception:
        old = {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")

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
        return rec

    def one_chmi(item):
        sid, wsi, name, elev, lat, lon = item
        rec = {"id": sid, "name": name, "e": elev, "lat": lat, "lon": lon, "src": "ČHMÚ " + wsi}
        try:
            rec["t"], rec["time"], snow = chmi_station(wsi)
            if snow is not None:
                rec["snow"] = snow
            print(f"OK   {sid}: {rec['t']} °C")
        except Exception as e:
            print(f"CHYBA {sid}: {e}", file=sys.stderr)
            prev = old.get(sid, {})
            rec["t"], rec["time"], rec["err"] = prev.get("t"), prev.get("time"), str(e)[:200]
        return rec

    # zdroje se stahují souběžně (pořadí ve výsledku zůstává)
    with ThreadPoolExecutor(max_workers=8) as ex:
        f_model = ex.submit(model_temps)
        out = list(ex.map(one_src, SOURCES)) + list(ex.map(one_chmi, CHMI))
    data = {"updated": now, "measured": out}
    try:
        data["model"] = f_model.result()
        print("OK   model Open-Meteo")
    except Exception as e:
        print(f"CHYBA model: {e}", file=sys.stderr)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
