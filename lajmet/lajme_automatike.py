"""
Lajme automatike nga mediat shqiptare (RSS).

Shfaqet vetëm titulli, burimi dhe linku drejt artikullit origjinal
(nuk kopjohet përmbajtja e artikujve të të tjerëve).

Funksionon si youtube.py: rezultati ruhet në cache. Kur kalojnë
RIFRESKO_SEKONDA, lajmet rifreskohen në sfond, ndërkohë vizitorët
shohin listën e mëparshme, kështu faqja nuk ngadalësohet kurrë.
"""
import calendar
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone as dt_timezone

import feedparser
import requests
from django.core.cache import caches

cache = caches["lajme"]  # cache në skedar, e përbashkët për të gjitha proceset
logger = logging.getLogger(__name__)

# Burimet (të testuara: kanë RSS që funksionon). Shto/hiq sipas dëshirës.
BURIMET = [
    # Shqipëri
    ("BalkanWeb", "https://www.balkanweb.com/feed/"),
    ("Euronews Albania", "https://euronews.al/feed"),
    ("Panorama", "https://www.panorama.com.al/feed/"),
    ("ABC News", "https://abcnews.al/feed/"),
    ("Vizion Plus", "https://www.vizionplus.tv/feed/"),
    ("RTSH", "https://rtsh.al/feed/"),
    ("Gazeta Shqiptare", "https://gazetashqiptare.al/feed/"),
    ("ATA", "https://ata.gov.al/feed/"),
    ("Reporter.al", "https://www.reporter.al/feed/"),
    ("Monitor", "https://www.monitor.al/feed/"),
    ("Faktoje", "https://faktoje.al/feed/"),
    # Kosovë
    ("Telegrafi", "https://telegrafi.com/feed/"),
    ("Gazeta Express", "https://www.gazetaexpress.com/feed/"),
    ("Koha", "https://www.koha.net/rss"),
    ("Insajderi", "https://insajderi.org/feed/"),
    ("Kallxo", "https://kallxo.com/feed/"),
]

CACHE_KEY = "lajme_automatike_v1"
LOCK_KEY = "lajme_automatike_lock"
RIFRESKO_SEKONDA = 10 * 60       # sa shpesh rifreskohen lajmet
MIN_SEKONDA = 5 * 60             # linku i rifreskimit s'punon më shpesh se kaq
CACHE_SEKONDA = 24 * 60 * 60     # sa gjatë mbahet lista e vjetër si rezervë
TIMEOUT = 6                      # sekonda për çdo burim
MAX_PER_BURIM = 3                # që një faqe e vetme të mos mbulojë seksionin
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    )
}


def _lexo_burimin(burimi):
    emri, url = burimi
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
        feed = feedparser.parse(resp.content)
    except Exception as e:
        logger.warning("RSS dështoi për %s: %s", emri, e)
        return []

    lajmet = []
    for entry in feed.entries[:15]:
        titulli = (entry.get("title") or "").strip()
        linku = (entry.get("link") or "").strip()
        if not titulli or not linku.startswith("http"):
            continue
        koha = entry.get("published_parsed") or entry.get("updated_parsed")
        data = (
            datetime.fromtimestamp(calendar.timegm(koha), tz=dt_timezone.utc)
            if koha else None
        )
        lajmet.append({
            "titulli": titulli,
            "linku": linku,
            "burimi": emri,
            "data": data,
        })
    return lajmet


def _merr_te_gjitha():
    with ThreadPoolExecutor(max_workers=8) as pool:
        rezultatet = pool.map(_lexo_burimin, BURIMET)

    te_gjitha, pare = [], set()
    for lista in rezultatet:
        for lajm in lista:
            celesi = lajm["titulli"].lower()
            if celesi in pare:
                continue
            pare.add(celesi)
            te_gjitha.append(lajm)

    min_data = datetime.min.replace(tzinfo=dt_timezone.utc)
    te_gjitha.sort(key=lambda l: l["data"] or min_data, reverse=True)
    return te_gjitha


def _rifresko():
    try:
        lajmet = _merr_te_gjitha()
        if lajmet:
            cache.set(CACHE_KEY, {"koha": time.time(), "lajmet": lajmet}, CACHE_SEKONDA)
    except Exception as e:
        logger.warning("Rifreskimi i lajmeve automatike dështoi: %s", e)
    finally:
        cache.delete(LOCK_KEY)


def rifresko_tani():
    """
    Thirret nga linku /lajme-automatike/rifresko/ (nga cron-job.org çdo 10 min).
    Kthen (u_rifreskua, numri_i_lajmeve).
    """
    te_dhenat = cache.get(CACHE_KEY)
    if te_dhenat and time.time() - te_dhenat["koha"] < MIN_SEKONDA:
        return False, len(te_dhenat["lajmet"])
    if not cache.add(LOCK_KEY, 1, 60):
        return False, len(te_dhenat["lajmet"]) if te_dhenat else 0
    _rifresko()
    te_dhenat = cache.get(CACHE_KEY)
    return True, len(te_dhenat["lajmet"]) if te_dhenat else 0


def merr_lajmet_automatike(limit=12):
    """Kthen lajmet më të fundit nga mediat, të ndara në mënyrë të barabartë."""
    te_dhenat = cache.get(CACHE_KEY)

    # Nuk ka lista (p.sh. pas një deploy-i) ose lista është e vjetër:
    # rifreskoje në sfond që vizitori të mos presë asnjëherë.
    if te_dhenat is None or time.time() - te_dhenat["koha"] > RIFRESKO_SEKONDA:
        if cache.add(LOCK_KEY, 1, 60):
            threading.Thread(target=_rifresko, daemon=True).start()

    if te_dhenat is None:
        return []  # seksioni shfaqet sapo të mbarojë marrja e parë

    rezultati, numri = [], {}
    for lajm in te_dhenat["lajmet"]:
        if numri.get(lajm["burimi"], 0) >= MAX_PER_BURIM:
            continue
        numri[lajm["burimi"]] = numri.get(lajm["burimi"], 0) + 1
        rezultati.append(lajm)
        if len(rezultati) >= limit:
            break
    return rezultati
