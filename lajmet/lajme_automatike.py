"""
AUTOPILOT: lajme automatike nga mediat shqiptare.

Çdo 10 minuta (thirret nga cron-job.org te /lajme-automatike/rifresko/):
  1. lexon RSS-të e mediave,
  2. zgjedh disa lajme të reja (nga burime të ndryshme, pa dublikata),
  3. Gemini e rishkruan çdo lajm me fjalët e veta në shqip,
  4. publikohet si Artikull me foto dhe kategori (burimi nuk shfaqet në faqe).

Konfigurimi (Render -> Environment):
  GEMINI_API_KEY   çelësi falas nga https://aistudio.google.com/apikey  (i detyrueshëm)
  GEMINI_MODEL     modeli (parazgjedhja: gemini-flash-latest)
  AUTOPILOT_PER_HERE  sa artikuj për çdo ekzekutim (parazgjedhja: 2)
  AUTOPILOT        vendos "0" për ta ndalur autopilotin
"""
import base64
import calendar
import io
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone as dt_timezone
from html import unescape
from html.parser import HTMLParser

import feedparser
import requests
from PIL import Image
from django.core.cache import caches
from django.db import close_old_connections
from django.utils.html import escape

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

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

LOCK_KEY = "autopilot_lock"
KOHA_KEY = "autopilot_koha_fundit"
TITUJT_KEY = "autopilot_titujt_origjinal"
MIN_SEKONDA = 5 * 60          # jo më shpesh se kaq (mbrojtje nga thirrjet e tepërta)
MAX_ORE = 6                   # merren vetëm lajme të 6 orëve të fundit
TIMEOUT = 8
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
    )
}


def _konfig():
    return {
        "aktiv": os.environ.get("AUTOPILOT", "1") != "0",
        "api_key": os.environ.get("GEMINI_API_KEY", "").strip(),
        "model": os.environ.get("GEMINI_MODEL", "gemini-flash-latest").strip(),
        "per_here": int(os.environ.get("AUTOPILOT_PER_HERE", "2") or 2),
    }


# ---------------------------------------------------------------- RSS

def _teksti_pa_html(html):
    teksti = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", " ", unescape(teksti)).strip()


def _foto_nga_entry(entry):
    for m in entry.get("media_content", []) + entry.get("media_thumbnail", []):
        if m.get("url"):
            return m["url"]
    for e in entry.get("enclosures", []):
        if e.get("type", "").startswith("image") and e.get("href"):
            return e["href"]
    html = entry.get("summary", "") + "".join(c.get("value", "") for c in entry.get("content", []))
    m = re.search(r'<img[^>]+src="(https?://[^"]+)"', html)
    return m.group(1) if m else ""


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
        koha = entry.get("published_parsed") or entry.get("updated_parsed")
        if not titulli or not linku.startswith("http") or not koha:
            continue
        lajmet.append({
            "titulli": unescape(titulli),
            "linku": linku,
            "burimi": emri,
            "data": datetime.fromtimestamp(calendar.timegm(koha), tz=dt_timezone.utc),
            "foto": _foto_nga_entry(entry),
            "teksti": _teksti_pa_html(
                "".join(c.get("value", "") for c in entry.get("content", []))
                or entry.get("summary", "")
            ),
        })
    return lajmet


def _merr_nga_rss():
    with ThreadPoolExecutor(max_workers=8) as pool:
        return [lajm for lista in pool.map(_lexo_burimin, BURIMET) for lajm in lista]


# ------------------------------------------------- Faqja e artikullit origjinal

class _LexuesFaqeje(HTMLParser):
    """Nxjerr paragrafët <p> dhe og:image nga faqja e artikullit."""

    def __init__(self):
        super().__init__()
        self.paragrafet, self.og_image = [], ""
        self._ne_p, self._copa = 0, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("property") == "og:image" and not self.og_image:
            self.og_image = a.get("content") or ""
        if tag == "p":
            self._ne_p += 1
            self._copa = []

    def handle_endtag(self, tag):
        if tag == "p" and self._ne_p:
            self._ne_p -= 1
            p = re.sub(r"\s+", " ", "".join(self._copa)).strip()
            if len(p) > 60:
                self.paragrafet.append(p)

    def handle_data(self, data):
        if self._ne_p:
            self._copa.append(data)


def _lexo_faqen(url):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        resp.raise_for_status()
        lexuesi = _LexuesFaqeje()
        lexuesi.feed(resp.text)
        return " ".join(lexuesi.paragrafet)[:8000], lexuesi.og_image
    except Exception as e:
        logger.warning("Faqja dështoi %s: %s", url, e)
        return "", ""


# ---------------------------------------------------------------- Fotot

FJALE_LOGO = ("logo", "default", "placeholder", "favicon", "no-image", "noimage", "fallback")
MAX_FOTO = 4
MIN_GJERESIA = 1000   # slider-i është ~1120px i gjerë: fotot më të vogla duken të turbullta

# Përshkrimi i kategorive për Gemini. Kategoritë e reja që shton në admin
# përdoren automatikisht (me emrin e tyre si përshkrim).
PERSHKRIMI_KATEGORIVE = {
    "Politikë": "politika shqiptare: qeveria, partitë, parlamenti, zgjedhjet, politikanët",
    "Aktualitet": "lajme të brendshme të Shqipërisë: kronikë, aksidente, krime, drejtësi, ekonomi, shoqëri, arsim, infrastrukturë",
    "Rajon": "Kosova, Maqedonia e Veriut, Mali i Zi, Serbia dhe Ballkani (përveç sportit dhe showbiz-it)",
    "Bota": "lajme ndërkombëtare jashtë Ballkanit (përveç sportit dhe showbiz-it)",
    "Sport": "sporti, futbolli, sportistët",
    "Lifestyle": (
        "showbiz, VIP, këngëtarë, aktorë, influencerë, reality show (Big Brother, BBVK), "
        "marrëdhënie, modë, bukuri, shëndet dhe mirëqenie, ushqim e receta, udhëtime, "
        "horoskop, kuriozitete"
    ),
}
KATEGORI_TE_NDALUARA = {"Opinion"}  # këto i shkruan vetëm redaksia
ASNJE = "ASNJË"


def _versioni_i_madh(url):
    """Provon versionin më të madh të fotos (WordPress -300x200, ?width=980)."""
    i_madh = re.sub(r"-\d{2,4}x\d{2,4}(\.(?:jpe?g|png|webp))", r"\1", url, flags=re.I)
    i_madh = re.sub(r"([?&](?:width|w)=)\d+", r"\g<1>1600", i_madh)
    return i_madh


def _foto_kandidate(lajm, og_image, te_gjitha):
    """Foto e lajmit + fotot e të njëjtit lajm nga mediat e tjera."""
    kandidate = [lajm["foto"], og_image]
    fjalet = _fjalet(lajm["titulli"])
    for tjeter in te_gjitha:
        if tjeter["burimi"] == lajm["burimi"] or not tjeter["foto"]:
            continue
        te_tjerat = _fjalet(tjeter["titulli"])
        if fjalet and te_tjerat and len(fjalet & te_tjerat) / len(fjalet | te_tjerat) >= 0.3:
            kandidate.append(tjeter["foto"])

    # Fotot që përdoren nga shumë lajme të të njëjtit burim janë foto standarde (logo)
    numri = {}
    for l in te_gjitha:
        if l["foto"]:
            numri[l["foto"]] = numri.get(l["foto"], 0) + 1

    rezultati = []
    for url in kandidate:
        if (url and url.startswith("http") and url not in rezultati
                and not any(f in url.lower() for f in FJALE_LOGO)
                and numri.get(url, 0) < 3):
            rezultati.append(url)
    return rezultati[:MAX_FOTO]


def _shkarko_foto(url):
    """
    Shkarkon foton (në versionin më të madh) dhe e zvogëlon për Gemini.
    Kthen (url_perfundimtar, base64 JPEG) ose None nëse foto është e vogël.
    """
    for provo in dict.fromkeys([_versioni_i_madh(url), url]):
        try:
            resp = requests.get(provo, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            img = Image.open(io.BytesIO(resp.content))
        except Exception as e:
            logger.info("Foto nuk u shkarkua %s: %s", provo, e)
            continue
        # E gjerë mjaftueshëm për slider-in, dhe horizontale (jo portret/katror)
        if img.width < MIN_GJERESIA or img.width < img.height * 1.3:
            continue
        img = img.convert("RGB")
        img.thumbnail((640, 640))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return provo, base64.b64encode(buf.getvalue()).decode()
    return None


def _foto_nga_wikimedia(kerkimi):
    """Foto e lirë (Wikimedia Commons) për subjektin kryesor të lajmit."""
    if not kerkimi:
        return ""
    try:
        resp = requests.get(
            "https://commons.wikimedia.org/w/api.php",
            params={
                "action": "query", "format": "json", "generator": "search",
                "gsrsearch": f"{kerkimi} filetype:bitmap", "gsrnamespace": 6, "gsrlimit": 8,
                "prop": "imageinfo", "iiprop": "url|mime|size|extmetadata", "iiurlwidth": 1600,
            },
            headers={"User-Agent": "KonfidencialeNewsBot/1.0 (https://konfidenciale.onrender.com)"},
            timeout=TIMEOUT,
        )
        faqet = sorted(resp.json().get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))
        for faqe in faqet:
            info = (faqe.get("imageinfo") or [{}])[0]
            emri = faqe.get("title", "").lower()
            if (info.get("mime") == "image/jpeg"
                    and info.get("width", 0) >= MIN_GJERESIA
                    and info.get("width", 0) >= info.get("height", 1) * 1.3
                    and not any(f in emri for f in ("logo", "flag", "map", "coat", "seal"))):
                meta = info.get("extmetadata", {})
                autori = _teksti_pa_html(meta.get("Artist", {}).get("value", ""))[:80]
                licenca = meta.get("LicenseShortName", {}).get("value", "")
                # Licencat CC kërkojnë përmendjen e autorit
                kredit = ", ".join(x for x in (autori, licenca) if x) or "Wikimedia Commons"
                return info.get("thumburl") or info.get("url", ""), kredit
    except Exception as e:
        logger.info("Wikimedia dështoi për '%s': %s", kerkimi, e)
    return "", ""


# ---------------------------------------------------------------- Gemini

class GeminiLimit(Exception):
    """Kufiri falas i Gemini u arrit (429): ndalo deri herën tjetër."""


def _shkruaj_me_gemini(lajm, teksti, kategorite, konfig, fotot=()):
    """fotot: lista e fotove (base64) që Gemini i kontrollon për logo."""
    lista_kategorive = "\n".join(
        f'- "{k}": {PERSHKRIMI_KATEGORIVE.get(k, k)}' for k in kategorite
    )
    prompt = f"""Je gazetar i portalit shqiptar "Konfidenciale News".
Shkruaj një artikull lajmi në gjuhën shqipe bazuar VETËM në faktet e materialit më poshtë.

Rregullat:
- Rishkruaje me fjalë të tjera: asnjë fjali nuk duhet të jetë e njëjtë me
  materialin. Ndrysho renditjen e fjalive dhe përdor sinonime, por ruaj
  saktësisht kuptimin e lajmit.
- Mos shto asnjë fakt, emër, numër apo citim që nuk është në material.
- Citimet e drejtpërdrejta të personave mund t'i ruash me thonjëza.
- Ton neutral dhe profesional, pa opinione.
- Titulli: me fjalë të ndryshme nga titulli origjinal (jo i njëjtë, jo vetëm me
  një fjalë të ndryshuar), por me të njëjtin kuptim; maksimumi 120 shkronja, pa clickbait.
- Mos përmend kurrë portalin, televizionin apo mediumin nga ku vjen lajmi
  (p.sh. mos shkruaj "sipas Telegrafit" apo "raporton BalkanWeb").
- 4 deri në 6 paragrafë.

KATEGORIA: zgjidh atë që i përshtatet më mirë lajmit:
{lista_kategorive}
Showbiz, VIP dhe reality show-t shkojnë GJITHMONË te "Lifestyle", jo te
"Aktualitet", edhe kur personi është nga Kosova ose nga bota.
Vendos "{ASNJE}" vetëm për reklama, artikuj të sponsorizuar ose lojëra shpërblyese.

FOTOT: janë bashkëngjitur {len(fotot)} foto, të numëruara 1 deri {len(fotot)} sipas radhës.
Te "foto" vendos numrin e fotos më të mirë për këtë lajm që NUK ka asnjë logo,
watermark, emër televizioni/portali, shirit me tekst, titull të shkruar mbi foto,
kornizë apo shirit të bardhë/ngjyrë në anë, kolazh, screenshot, dhe që është e
qartë (jo e turbullt). Nëse asnjë foto nuk i plotëson këto kushte, vendos 0.
Te "foto_kerkim" shkruaj 2-4 fjalë në anglisht për të kërkuar një foto të
subjektit kryesor (p.sh. emri i personit, ose "Tirana protest").

Titulli origjinal: {lajm["titulli"]}

Materiali:
{teksti}
"""
    pjeset_hyrese = [{"text": prompt}] + [
        {"inlineData": {"mimeType": "image/jpeg", "data": f}} for f in fotot
    ]
    trupi = {
        "contents": [{"parts": pjeset_hyrese}],
        "generationConfig": {
            "temperature": 0.5,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {
                    "titulli": {"type": "STRING"},
                    "paragrafet": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "kategoria": {"type": "STRING", "enum": list(kategorite) + [ASNJE]},
                    "foto": {"type": "INTEGER"},
                    "foto_kerkim": {"type": "STRING"},
                },
                "required": ["titulli", "paragrafet", "kategoria", "foto", "foto_kerkim"],
            },
        },
    }
    resp = requests.post(
        GEMINI_URL.format(model=konfig["model"]),
        headers={"x-goog-api-key": konfig["api_key"], "Content-Type": "application/json"},
        json=trupi,
        timeout=90,
    )
    if resp.status_code == 429:
        raise GeminiLimit(resp.text[:200])
    resp.raise_for_status()
    pjeset = resp.json()["candidates"][0]["content"]["parts"]
    rezultati = json.loads("".join(p.get("text", "") for p in pjeset))
    paragrafet = [p.strip() for p in rezultati.get("paragrafet", []) if p.strip()]
    if not rezultati.get("titulli") or len(paragrafet) < 2:
        raise ValueError("Gemini ktheu përgjigje të paplotë")
    return {
        "titulli": rezultati["titulli"].strip()[:200],
        "paragrafet": paragrafet,
        "kategoria": rezultati.get("kategoria"),
        "foto": int(rezultati.get("foto") or 0),
        "foto_kerkim": (rezultati.get("foto_kerkim") or "").strip(),
    }


# ------------------------------------------------------------ Dublikatat

def _fjalet(titulli):
    return {f for f in re.findall(r"\w+", titulli.lower()) if len(f) > 3}


def _eshte_dublikate(titulli, titujt_e_pare):
    fjalet = _fjalet(titulli)
    if not fjalet:
        return False
    for te_pare in titujt_e_pare:
        tjetra = set(te_pare)
        if tjetra and len(fjalet & tjetra) / len(fjalet | tjetra) >= 0.45:
            return True
    return False


# --------------------------------------------------------------- Autopiloti

def _zgjidh_lajmet(lajmet, sa, titujt_e_pare):
    from .models import Artikull

    kufiri = datetime.now(dt_timezone.utc) - timedelta(hours=MAX_ORE)
    te_reja = [l for l in lajmet if l["data"] >= kufiri]
    te_reja.sort(key=lambda l: l["data"], reverse=True)

    ekzistojne = set(
        Artikull.objects.filter(burimi_url__in=[l["linku"] for l in te_reja])
        .values_list("burimi_url", flat=True)
    )

    # Një për burim në çdo raund, që të ketë larmi burimesh
    sipas_burimit = {}
    for l in te_reja:
        if l["linku"] not in ekzistojne:
            sipas_burimit.setdefault(l["burimi"], []).append(l)

    zgjedhur, raundi = [], 0
    while len(zgjedhur) < sa * 6 and any(len(v) > raundi for v in sipas_burimit.values()):
        for lista in sipas_burimit.values():
            if len(lista) > raundi:
                l = lista[raundi]
                if not _eshte_dublikate(l["titulli"], titujt_e_pare + [list(_fjalet(z["titulli"])) for z in zgjedhur]):
                    zgjedhur.append(l)
        raundi += 1
    return zgjedhur  # kandidatë (më shumë se `sa`, në rast se disa dështojnë)


def _publiko(lajm, konfig, kategorite_db, te_gjitha, thirrjet):
    from .models import Artikull

    teksti_faqes, og_image = _lexo_faqen(lajm["linku"])
    teksti = teksti_faqes if len(teksti_faqes) > len(lajm["teksti"]) else lajm["teksti"]
    if len(teksti) < 200:
        logger.info("Autopilot: teksti shumë i shkurtër, kalohet: %s", lajm["linku"])
        return None

    # Fotot kandidate (të mëdha, pa logo në emër), të shkarkuara për kontroll nga Gemini
    urls, fotot = [], []
    for url in _foto_kandidate(lajm, og_image, te_gjitha):
        rez = _shkarko_foto(url)
        if rez:
            urls.append(rez[0])
            fotot.append(rez[1])
    if not fotot:
        # Asnjë foto e madhe: kalohet pa e thirrur Gemini (kursen kuotën falas)
        logger.info("Autopilot: pa foto të madhe, kalohet: %s", lajm["linku"])
        return None

    emrat = [k for k in kategorite_db if k not in KATEGORI_TE_NDALUARA]
    thirrjet["gemini"] += 1
    r = _shkruaj_me_gemini(lajm, teksti, emrat, konfig, fotot)

    kat = kategorite_db.get(r["kategoria"])
    if kat is None:
        # Reklamë / i sponsorizuar: nuk publikohet.
        logger.info("Autopilot: pa kategori, kalohet: %s", lajm["titulli"])
        return None

    # Foto pa logo: e zgjedhura nga Gemini, përndryshe nga Wikimedia, përndryshe pa foto
    foto, kredit = "", ""
    if 1 <= r["foto"] <= len(urls):
        foto = urls[r["foto"] - 1]
    else:
        foto, kredit = _foto_nga_wikimedia(r["foto_kerkim"])

    permbajtja = "".join(f"<p>{escape(p)}</p>" for p in r["paragrafet"])
    if foto and kredit:
        # Vetëm për fotot nga Wikimedia: licenca e kërkon emrin e autorit
        permbajtja += f"<p><small><em>Foto: {escape(kredit)}</em></small></p>"

    return Artikull.objects.create(
        titulli=r["titulli"],
        permbajtja=permbajtja,
        kategoria=kat,
        burimi_emri=lajm["burimi"],
        burimi_url=lajm["linku"],
        foto_jashtme=foto if len(foto) <= 500 else "",
    )


def ekzekuto_autopilotin():
    """Një ekzekutim i plotë. Kthen numrin e artikujve të publikuar."""
    from .models import Kategoria

    konfig = _konfig()
    if not konfig["aktiv"] or not konfig["api_key"]:
        logger.warning("Autopilot joaktiv: mungon GEMINI_API_KEY ose AUTOPILOT=0")
        return 0

    kategorite_db = {k.emri: k for k in Kategoria.objects.all()}
    if not kategorite_db:
        return 0

    titujt_e_pare = cache.get(TITUJT_KEY) or []
    te_gjitha = _merr_nga_rss()
    kandidatet = _zgjidh_lajmet(te_gjitha, konfig["per_here"], titujt_e_pare)

    publikuar = 0
    thirrjet = {"gemini": 0}
    max_thirrje = konfig["per_here"] + 2  # kufi për kuotën falas të Gemini
    for lajm in kandidatet:
        if publikuar >= konfig["per_here"] or thirrjet["gemini"] >= max_thirrje:
            break
        try:
            if _publiko(lajm, konfig, kategorite_db, te_gjitha, thirrjet):
                publikuar += 1
                titujt_e_pare.append(list(_fjalet(lajm["titulli"])))
        except GeminiLimit as e:
            logger.warning("Autopilot: kufiri i Gemini u arrit: %s", e)
            break
        except Exception as e:
            logger.warning("Autopilot dështoi për %s: %s", lajm["linku"], e)

    cache.set(TITUJT_KEY, titujt_e_pare[-300:], 24 * 60 * 60)
    logger.info("Autopilot: u publikuan %s artikuj", publikuar)
    return publikuar


def _ne_sfond():
    try:
        ekzekuto_autopilotin()
    except Exception as e:
        logger.warning("Autopilot dështoi: %s", e)
    finally:
        cache.delete(LOCK_KEY)
        close_old_connections()


def nis_autopilotin():
    """
    Nis një ekzekutim në sfond (që cron-job.org të mos presë).
    Kthen një tekst të shkurtër statusi.
    """
    konfig = _konfig()
    if not konfig["aktiv"]:
        return "autopilot joaktiv (AUTOPILOT=0)"
    if not konfig["api_key"]:
        return "mungon GEMINI_API_KEY"
    koha_fundit = cache.get(KOHA_KEY)
    if koha_fundit and time.time() - koha_fundit < MIN_SEKONDA:
        return "ok (u ekzekutua së fundmi)"
    if not cache.add(LOCK_KEY, 1, 5 * 60):
        return "ok (po punon)"
    cache.set(KOHA_KEY, time.time(), 24 * 60 * 60)
    threading.Thread(target=_ne_sfond, daemon=True).start()
    return "ok (u nis)"
