"""Stáhne naměřené teploty pro Rokytnici nad Jizerou a uloží je do teploty.json.

Zdroje:
  - kamera Dolní náměstí (rokytnice.com) - teplota vpálená do snímku, čte se přes OCR
  - kamery Hydronet na Lysé hoře - teplota vpálená do snímku, OCR
  - web Nahoru Resortu - teplota přímo v HTML
  - stanice ČHMÚ (otevřená data opendata.chmi.cz, 10minutová data) - teplota, u Dvoraček i sníh

Spouští ho GitHub Actions (viz .github/workflows/teploty.yml).
"""
import io
import json
import re
import sys
from datetime import datetime, timedelta, timezone

import requests
from PIL import Image, ImageOps
import pytesseract

UA = {"User-Agent": "Mozilla/5.0 (rokytno-webkamery; github actions)"}
TEMP_RE = re.compile(r"Teplota\s*[:;]?\s*([-−–]?\s*\d{1,2}\s*[.,]\s*\d)")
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


def src_lysa():
    err = None
    for cam in ("lysa-jih", "lysa-zapad", "lysa-vychod", "lysa-sever"):
        try:
            img = get_image(f"https://www.hydronet.cz/{cam}/now.jpg")
            return ocr_temp(img, (0.86, 0.0, 1.0, 0.10), 3)
        except Exception as e:  # zkusí další kameru
            err = e
    raise err


def src_nahoru():
    r = requests.get("https://rokytnice.nhr.cz/slopeschairlifts", headers=UA, timeout=30)
    r.raise_for_status()
    m = re.search(r'weather-widget-tiny-value">\s*([-−]?\d+(?:[.,]\d+)?)\s*°C', r.text)
    if not m:
        raise ValueError("teplota na webu nenalezena")
    return num(m.group(1))


CHMI_URL = "https://opendata.chmi.cz/meteorology/climate/now/data/10m-{wsi}-{d}.json"
# id, WSI, název, výška (metadata ČHMÚ)
CHMI = [
    ("chmi-dvor", "0-203-0-10501021001", "Dvoračky (ČHMÚ)", 1115),
    ("chmi-harr", "0-203-0-11606", "Harrachov (ČHMÚ)", 675),
    ("chmi-vys", "0-203-0-10501078001", "Vysoké nad Jizerou (ČHMÚ)", 695),
    ("chmi-desna", "0-203-0-11605", "Desná, Souš (ČHMÚ)", 772),
    ("chmi-ben", "0-203-0-11644", "Benecko (ČHMÚ)", 780),
    ("chmi-prich", "0-203-0-10501066001", "Příchovice (ČHMÚ)", 830),
    ("chmi-jiz", "0-203-0-11559", "Kořenov, Jizerka (ČHMÚ)", 858),
    ("chmi-labska", "0-203-0-11640", "Labská bouda (ČHMÚ)", 1320),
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
        t = [v for v in rows if v[1] == "T" and v[3] is not None]
        if not t:
            continue
        snow = [v for v in rows if v[1] == "SCEa" and v[3] is not None]
        last = t[-1]
        return float(last[3]), last[2].replace("Z", "+00:00"), (float(snow[-1][3]) if snow else None)
    raise ValueError("žádná data T")


SOURCES = [
    # id, název, nadmořská výška (None = neznámá), zdroj, funkce
    ("dolni", "Rokytnice – Dolní náměstí", None, "kamera rokytnice.com", src_dolni),
    ("lysa", "Lysá hora (Hydronet)", 1290, "kamera hydronet.cz", src_lysa),
    ("nahoru", "Nahoru Resort", None, "web rokytnice.nhr.cz", src_nahoru),
]


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            old = {m["id"]: m for m in json.load(f).get("measured", [])}
    except Exception:
        old = {}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    out = []
    for sid, name, elev, src, fn in SOURCES:
        rec = {"id": sid, "name": name, "e": elev, "src": src}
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
        out.append(rec)
    for sid, wsi, name, elev in CHMI:
        rec = {"id": sid, "name": name, "e": elev, "src": "ČHMÚ " + wsi}
        try:
            rec["t"], rec["time"], snow = chmi_station(wsi)
            if snow is not None:
                rec["snow"] = snow
            print(f"OK   {sid}: {rec['t']} °C")
        except Exception as e:
            print(f"CHYBA {sid}: {e}", file=sys.stderr)
            prev = old.get(sid, {})
            rec["t"], rec["time"], rec["err"] = prev.get("t"), prev.get("time"), str(e)[:200]
        out.append(rec)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"updated": now, "measured": out}, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
