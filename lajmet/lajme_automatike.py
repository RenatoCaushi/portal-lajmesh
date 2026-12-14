"""
AUTOPILOT: lajme automatike nga mediat shqiptare.

Çdo 15 minuta (thirret nga cron-job.org te /lajme-automatike/rifresko/):
  1. lexon RSS-të e mediave,
  2. rendit lajmet sipas rëndësisë (urgjente / politike / sa media i kanë),
  3. Gemini e rishkruan çdo lajm me NJË thirrje (titull, tekst, kategori, foto, etiketa),
  4. publikohet si Artikull me foto dhe kategori (burimi nuk shfaqet në faqe).
Sa lajme publikohen në orë e vendos buxheti ditor i Gemini (shih kuota.py).

Konfigurimi (Render -> Environment):
  GEMINI_API_KEY     çelësi falas nga https://aistudio.google.com/apikey  (i detyrueshëm)
  GEMINI_MODEL       modeli (parazgjedhja: gemini-flash-lite-latest)
  GEMINI_RPD         limiti ditor i projektit (opsional, mësohet edhe vetë)
  AUTOPILOT_MAX_ORE  maksimumi i artikujve në orë (parazgjedhja: 10)
  AUTOPILOT          vendos "0" për ta ndalur autopilotin
"""
import base64
import calendar
import io
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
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

from . import kuota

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
        # Flash-Lite: limiti falas ditor shumë më i lartë se Flash, mjafton për shqipen
        "model": os.environ.get("GEMINI_MODEL", "gemini-flash-lite-latest").strip(),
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
        logger.debug("RSS dështoi për %s: %s", emri, e)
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
        logger.debug("Faqja dështoi %s: %s", url, e)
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
            logger.debug("Foto nuk u shkarkua %s: %s", provo, e)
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
        return "", ""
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
        logger.debug("Wikimedia dështoi për '%s': %s", kerkimi, e)
    return "", ""


# ---------------------------------------------------------------- Gemini

class GeminiLimit(Exception):
    """Kufiri falas i Gemini u arrit (429). `teksti` mban gabimin e plotë të Google."""

    def __init__(self, teksti):
        super().__init__(teksti[:200])
        self.teksti = teksti


def _thirr_gemini(trupi, konfig):
    """Një thirrje Gemini me përgjigje JSON. 429 -> GeminiLimit."""
    resp = requests.post(
        GEMINI_URL.format(model=konfig["model"]),
        headers={"x-goog-api-key": konfig["api_key"], "Content-Type": "application/json"},
        json=trupi,
        timeout=90,
    )
    if resp.status_code == 429:
        raise GeminiLimit(resp.text)
    resp.raise_for_status()
    pjeset = resp.json()["candidates"][0]["content"]["parts"]
    return json.loads("".join(p.get("text", "") for p in pjeset))


def _foto_eshte_e_paster(foto_b64, konfig):
    """Kontroll vetëm i fotos (për riparimin e artikujve pa foto): pa logo, pa tekst mbi të."""
    rezultati = _thirr_gemini({
        "contents": [{"parts": [
            {"text": (
                "A është kjo foto e përshtatshme si foto kryesore e një lajmi? Duhet të mos ketë "
                "asnjë logo, watermark, emër televizioni/portali, shirit me tekst, titull të "
                "shkruar mbi foto, kornizë, kolazh apo screenshot, dhe të jetë e qartë."
            )},
            {"inlineData": {"mimeType": "image/jpeg", "data": foto_b64}},
        ]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": {
                "type": "OBJECT",
                "properties": {"e_pershtatshme": {"type": "BOOLEAN"}},
                "required": ["e_pershtatshme"],
            },
        },
    }, konfig)
    return bool(rezultati.get("e_pershtatshme"))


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
- Drejtshkrimi: korrigjo gabimet e shtypit dhe të drejtshkrimit të materialit
  (p.sh. "Inverstimi" -> "Investimi") dhe përdor gjithmonë shkronjat ë dhe ç ku
  duhen (jo "e"/"c" në vend të tyre), si në titull ashtu edhe në tekst. Mos e
  ndrysho kuptimin, emrat e përveçëm apo numrat, dhe mos e bëj titullin clickbait.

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

ETIKETAT: te "etiketat" vendos 2 deri në 4 etiketa të shkurtra në shqip për
personat, vendet, institucionet ose temat kryesore (p.sh. "Edi Rama", "SPAK",
"Tirana", "Futboll"), secila maksimumi 3 fjalë.

Titulli origjinal: {lajm["titulli"]}

Materiali:
{teksti}
"""
    # Çdo foto me numrin e saj përpara, që modeli të mos gabojë numërimin
    pjeset_hyrese = [{"text": prompt}]
    for i, f in enumerate(fotot, 1):
        pjeset_hyrese += [{"text": f"Foto {i}:"}, {"inlineData": {"mimeType": "image/jpeg", "data": f}}]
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
                    "etiketat": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["titulli", "paragrafet", "kategoria", "foto", "foto_kerkim", "etiketat"],
            },
        },
    }
    rezultati = _thirr_gemini(trupi, konfig)
    paragrafet = [p.strip() for p in rezultati.get("paragrafet", []) if p.strip()]
    if not rezultati.get("titulli") or len(paragrafet) < 2:
        raise ValueError("Gemini ktheu përgjigje të paplotë")
    return {
        "titulli": rezultati["titulli"].strip()[:200],
        "paragrafet": paragrafet,
        "kategoria": rezultati.get("kategoria"),
        "foto": int(rezultati.get("foto") or 0),
        "foto_kerkim": (rezultati.get("foto_kerkim") or "").strip(),
        "etiketat": [
            e.strip()[:50] for e in rezultati.get("etiketat") or [] if isinstance(e, str) and e.strip()
        ][:4],
    }


# ------------------------------------------------------------ Dublikatat

def _fjalet(titulli):
    return {f for f in re.findall(r"\w+", titulli.lower()) if len(f) > 3}


def _pa_theks(teksti):
    """'Vrasje në Tiranë, Ramë' -> 'vrasje ne tirane, rame' (për krahasim fjalësh)."""
    pa = unicodedata.normalize("NFKD", teksti.lower())
    return "".join(c for c in pa if not unicodedata.combining(c))


# Fjalë shumë të zakonshme që nuk tregojnë asgjë për lajmin
FJALE_BOSHE = set(
    "eshte jane kane kete keto ato qe nga per dhe por nje ishte deri pas para gjate sipas "
    "mund duhet tani sot dite vite viti thene tha kishte nese edhe vetem kur cila cili "
    "tyre saj tij ketij asaj video foto".split()
)
# I njëjti lajm: teksti (titull + fillimi) ngjan >= NJE_LAJM, ose vetëm titujt >= NJE_TITULL.
# Vlerat u zgjodhën duke krahasuar RSS-të reale (p.sh. KAPtec, FSK, armëpushimi).
NJE_LAJM = 0.35
NJE_TITULL = 0.55


def _shenjat(teksti):
    """Rrënjët e fjalëve (5 shkronjat e para, pa theks): 'Forcës'/'Forca' -> 'forca'/'force'."""
    return frozenset(
        f[:5] for f in re.findall(r"[a-z0-9]+", _pa_theks(teksti))
        if len(f) >= 4 and f not in FJALE_BOSHE
    )


def _shenjat_e_lajmit(lajm):
    """(shenjat e titullit, shenjat e titullit + fillimit të tekstit)"""
    return _shenjat(lajm["titulli"]), _shenjat(lajm["titulli"] + " " + lajm["teksti"][:250])


class _Krahasuesi:
    """
    Ngjashmëria e dy lajmeve: fjalët e përbashkëta, ku fjalët e rralla (emra, vende:
    'KAPtec', 'Gjilan') peshojnë më shumë se ato që dalin në shumë lajme ('Kosovë').
    """

    def __init__(self, grupet):
        df = {}
        for s in grupet:
            for f in s:
                df[f] = df.get(f, 0) + 1
        # Minimumi: edhe me pak lajme (p.sh. kur disa RSS dështojnë) peshat mbeten të arsyeshme
        self._n = max(len(grupet), 150) + 1
        self._df = df

    def _pesha(self, shenjat):
        return sum(math.log(self._n / (self._df.get(f, 0) + 1)) for f in shenjat)

    def ngjashmeria(self, a, b):
        if not a or not b:
            return 0.0
        poshte = min(self._pesha(a), self._pesha(b))
        return self._pesha(a & b) / poshte if poshte > 0 else 0.0

    def i_njejti(self, a, b):
        """a, b: (shenjat e titullit, shenjat e plota)."""
        return (self.ngjashmeria(a[1], b[1]) >= NJE_LAJM
                or self.ngjashmeria(a[0], b[0]) >= NJE_TITULL)


# --------------------------------------------------------------- Autopiloti

# Fjalë që e bëjnë një lajm urgjent (pa shkronjat ë/ç, me shkronja të vogla)
FJALE_URGJENTE = re.compile(
    r"\b(vras|vritet|vriten|u vra|atentat|shperth|eksploziv|granat|termet|plagos|"
    r"qellohet|qelloi|te shtena|pengmarr|rrembye|rrembim|zjarr i madh|permbytj|"
    r"dorehiq|dorehoq|lajm i fundit|urgjent|breaking)"
)
# Politikë e madhe: rritet rëndësia, por vetëm kjo nuk e bën urgjent
FJALE_POLITIKE = re.compile(
    r"\b(rama|rames|ramen|berish|kryeministr|qeveri|kuvend|parlament|zgjedhj|"
    r"president|begaj|kurti|spak|opozit|ministr|veliaj|meta)\b"
)
# Kategoria e pritur (para Gemini), vetëm për t'i përzier kategoritë në çdo orë.
# Renditja ka rëndësi: sporti dhe showbiz-i fitojnë mbi vendin.
BURIMET_KOSOVE = {"Telegrafi", "Gazeta Express", "Koha", "Insajderi", "Kallxo"}
KATEGORITE_E_PRITURA = [
    ("Sport", re.compile(
        r"\b(futboll|ndeshj|golin|golat|kampionat|superlig|champions|trajner|lojtar|sulmues|"
        r"basketboll|tenis|uefa|fifa|serie a|premier league|la liga|stadium|transferim)"
    )),
    ("Lifestyle", re.compile(
        r"\b(showbiz|bbvk|big brother|kengetar|aktor|aktore|modelja|influencer|vip|dasm|"
        r"horoskop|recet|fustan|instagram|tiktok|reality|koncert|film|serial)"
    )),
    ("Rajon", re.compile(
        r"\b(kosov|prishtin|kurti|osmani|serbi|vucic|beograd|maqedoni|shkup|mali i zi|"
        r"podgoric|bosnj|ballkan|mitrovic)"
    )),
    ("Bota", re.compile(
        r"\b(trump|putin|zelensk|ukrain|rusi|gaza|izrael|iran|kina|shba|amerik|"
        r"bashkimi europian|g20|g-20|nato|britan|franc|gjermani|itali|meloni|macron|papa)"
    )),
    ("Politikë", FJALE_POLITIKE),
]
MAX_KANDIDATE = 30
MAX_NGA_BURIMI = 2


def _kategoria_e_pritur(lajm):
    teksti = _pa_theks(lajm["titulli"] + " " + lajm["teksti"][:300])
    for kategoria, fjalet in KATEGORITE_E_PRITURA:
        if fjalet.search(teksti):
            return kategoria
    return "Rajon" if lajm["burimi"] in BURIMET_KOSOVE else "Aktualitet"


def _rendesia(grupi, kur):
    """
    Pikët e rëndësisë dhe a është urgjent, për një grup (i njëjti lajm nga disa media):
    - sa media e kanë (lajmet e mëdha i shkruajnë të gjithë),
    - fjalë urgjente (vrasje, atentat, tërmet...) ose politikë e madhe,
    - sa i ri është.
    """
    burimet = {l["burimi"] for l in grupi}
    teksti = " ".join(_pa_theks(l["titulli"] + " " + l["teksti"][:300]) for l in grupi[:3])
    urgjent = bool(FJALE_URGJENTE.search(teksti)) or len(burimet) >= 3
    politike = bool(FJALE_POLITIKE.search(teksti))
    me_i_ri = max(l["data"] for l in grupi)
    ore_vjeter = max(0.0, (kur - me_i_ri).total_seconds() / 3600)
    pike = (
        3 * (len(burimet) - 1)
        + (6 if urgjent else 0)
        + (3 if politike else 0)
        + max(0.0, 2 * (1 - ore_vjeter / MAX_ORE))
    )
    return pike, urgjent


def _renditja_e_burimit(lajm):
    """Burimi më i mirë i një grupi: me foto, me më shumë tekst, më lart në listën BURIMET."""
    radha = next((i for i, (emri, _) in enumerate(BURIMET) if emri == lajm["burimi"]), 99)
    return (not lajm["foto"], -min(len(lajm["teksti"]), 1500), radha)


def _grupet(lajmet, krahasuesi):
    """
    Bashkon versionet e të njëjtit lajm nga media të ndryshme. Një lajm hyn në grup
    vetëm nëse i ngjan lajmit të parë të grupit (jo zinxhir: G20 -> Putin -> Ukrainë).
    """
    grupet = []
    for l in sorted(lajmet, key=lambda l: l["data"], reverse=True):
        for g in grupet:
            if krahasuesi.i_njejti(l["shenjat"], g[0]["shenjat"]):
                g.append(l)
                break
        else:
            grupet.append([l])
    return grupet


def _te_publikuarat(kur):
    """Artikujt e autopilotit të 24 orëve të fundit: (linqet, shenjat e tekstit të rishkruar)."""
    from django.utils.html import strip_tags

    from .models import Artikull

    artikujt = Artikull.objects.filter(
        burimi_url__isnull=False, data_publikimit__gte=kur - timedelta(hours=24)
    ).values_list("burimi_url", "titulli", "permbajtja")
    linqet, shenjat = set(), []
    for linku, titulli, permbajtja in artikujt:
        linqet.add(linku)
        shenjat.append(_shenjat_e_lajmit({"titulli": titulli, "teksti": strip_tags(permbajtja)}))
    return linqet, shenjat


def _sa_ne_ore_te_fundit(kur):
    """Sa artikuj ka secila kategori në 3 orët e fundit (për t'i përzier)."""
    from django.db.models import Count

    from .models import Artikull

    return dict(
        Artikull.objects.filter(data_publikimit__gte=kur - timedelta(hours=3))
        .values_list("kategoria__emri").annotate(n=Count("id"))
    )


def _perzier_kategorite(grupet, te_fundit):
    """
    Urgjentet të parat; pastaj me radhë nga çdo kategori (ajo me më pak artikuj
    në 3 orët e fundit e para), që ora të mos mbushet vetëm me Rajon.
    """
    urgjente = [g for g in grupet if g["urgjent"]]
    radhet = {}
    for g in grupet:
        if not g["urgjent"]:
            radhet.setdefault(g["kategoria_e_pritur"], []).append(g)
    numri = {k: te_fundit.get(k, 0) for k in radhet}
    rezultati = list(urgjente)
    for g in urgjente:
        numri[g["kategoria_e_pritur"]] = numri.get(g["kategoria_e_pritur"], 0) + 1
    while any(radhet.values()):
        kategoria = min((k for k in radhet if radhet[k]), key=lambda k: (numri[k], -radhet[k][0]["pike"]))
        rezultati.append(radhet[kategoria].pop(0))
        numri[kategoria] += 1
    return rezultati


def _zgjidh_lajmet(lajmet, kur=None):
    """
    Kandidatët: një për çdo lajm (grup versionesh nga media të ndryshme), pa lajmet
    e publikuara tashmë, të renditur sipas rëndësisë dhe të përzier sipas kategorive.
    Çdo kandidat: {"anetaret": [versionet, burimi më i mirë i pari], "pike", "urgjent", ...}
    """
    kur = kur or datetime.now(dt_timezone.utc)
    linqet_e_publikuara, shenjat_e_publikuara = _te_publikuarat(kur)

    for l in lajmet:
        l["shenjat"] = _shenjat_e_lajmit(l)
    krahasuesi = _Krahasuesi([l["shenjat"][1] for l in lajmet] + [s[1] for s in shenjat_e_publikuara])
    kufiri = kur - timedelta(hours=MAX_ORE)

    kandidatet = []
    for grupi in _grupet(lajmet, krahasuesi):
        te_reja = [l for l in grupi if l["data"] >= kufiri]
        if not te_reja:
            continue
        # I mbuluar: një version është publikuar, ose i ngjan një artikulli të publikuar
        if any(l["linku"] in linqet_e_publikuara for l in grupi):
            continue
        if any(krahasuesi.i_njejti(l["shenjat"], s) for l in grupi for s in shenjat_e_publikuara):
            continue
        pike, urgjent = _rendesia(grupi, kur)
        anetaret = sorted(te_reja, key=_renditja_e_burimit)
        kandidatet.append({
            "anetaret": anetaret,
            "pike": pike,
            "urgjent": urgjent,
            "kategoria_e_pritur": _kategoria_e_pritur(anetaret[0]),
        })

    kandidatet.sort(key=lambda g: g["pike"], reverse=True)
    nga_burimi, zgjedhur = {}, []
    for g in kandidatet:
        burimi = g["anetaret"][0]["burimi"]
        if nga_burimi.get(burimi, 0) >= MAX_NGA_BURIMI:
            continue  # larmi burimesh
        nga_burimi[burimi] = nga_burimi.get(burimi, 0) + 1
        zgjedhur.append(g)
        if len(zgjedhur) >= MAX_KANDIDATE:
            break
    return _perzier_kategorite(zgjedhur, _sa_ne_ore_te_fundit(kur))


def _pergatit(lajm, te_gjitha):
    """
    Gjithçka që NUK kërkon Gemini: teksti i plotë dhe fotot e mëdha.
    Kthen (teksti, urls, fotot) ose arsyen pse kalohet ("shkurter" / "pa_foto").
    """
    teksti_faqes, og_image = _lexo_faqen(lajm["linku"])
    teksti = teksti_faqes if len(teksti_faqes) > len(lajm["teksti"]) else lajm["teksti"]
    if len(teksti) < 200:
        return "shkurter"

    # Fotot kandidate (të mëdha, pa logo në emër), të shkarkuara për kontroll nga Gemini
    urls, fotot = [], []
    for url in _foto_kandidate(lajm, og_image, te_gjitha):
        rez = _shkarko_foto(url)
        if rez:
            urls.append(rez[0])
            fotot.append(rez[1])
    if not fotot:
        return "pa_foto"  # kalohet pa e thirrur Gemini (kursen kuotën)
    return teksti, urls, fotot


def _ruaj_etiketat(artikulli, emrat):
    from .models import Tag

    for emri in emrat:
        tag = Tag.objects.filter(emri__iexact=emri).first() or Tag.objects.create(emri=emri)
        artikulli.tagjet.add(tag)


def _publiko(lajm, konfig, kategorite_db, teksti, urls, fotot):
    """
    NJË thirrje Gemini (titull + tekst + kategori + foto + etiketa), pastaj ruajtja.
    Kthen Artikullin, ose arsyen pse nuk u publikua ("refuzuar" / "foto_refuzuar").
    """
    from .models import Artikull

    emrat = [k for k in kategorite_db if k not in KATEGORI_TE_NDALUARA]
    r = _shkruaj_me_gemini(lajm, teksti, emrat, konfig, fotot)

    kat = kategorite_db.get(r["kategoria"])
    if kat is None:
        return "refuzuar"  # reklamë / i sponsorizuar: nuk publikohet

    # Foto pa logo: e zgjedhura nga Gemini, përndryshe nga Wikimedia
    foto, kredit = "", ""
    if 1 <= r["foto"] <= len(urls):
        foto = urls[r["foto"] - 1]
    else:
        foto, kredit = _foto_nga_wikimedia(r["foto_kerkim"])
    if not foto or len(foto) > 500:
        # Asnjë artikull pa foto: lajmi kalohet
        return "foto_refuzuar"

    permbajtja = "".join(f"<p>{escape(p)}</p>" for p in r["paragrafet"])
    if kredit:
        # Vetëm për fotot nga Wikimedia: licenca e kërkon emrin e autorit
        permbajtja += f"<p><small><em>Foto: {escape(kredit)}</em></small></p>"

    artikulli = Artikull.objects.create(
        titulli=r["titulli"],
        permbajtja=permbajtja,
        kategoria=kat,
        burimi_emri=lajm["burimi"],
        burimi_url=lajm["linku"],
        foto_jashtme=foto,
    )
    _ruaj_etiketat(artikulli, r["etiketat"])
    return artikulli


MAX_RIPARIME = 3  # artikuj pa foto që riparohen në një ekzekutim


def _artikujt_pa_foto(kur):
    from django.db.models import Q

    from .models import Artikull

    return Artikull.objects.filter(
        Q(foto="") | Q(foto__isnull=True),
        burimi_url__isnull=False, eshte_publikuar=True, foto_media__isnull=True,
        foto_jashtme="", data_publikimit__gte=kur - timedelta(hours=24),
    )


def _riparo_fotot(konfig, kur, stat):
    """
    Artikujt e autopilotit pa foto: merr og:image nga linku i burimit, e kontrollon
    (madhësia, emri, Gemini për logo) dhe e ruan; nëse nuk ka foto të mirë, artikulli
    hiqet nga publikimi. Hedh GeminiLimit nëse kuota mbaron.
    """
    for artikulli in _artikujt_pa_foto(kur)[:MAX_RIPARIME]:
        _, og_image = _lexo_faqen(artikulli.burimi_url)
        foto = None
        if (og_image.startswith("http") and len(og_image) <= 500
                and not any(f in og_image.lower() for f in FJALE_LOGO)):
            foto = _shkarko_foto(og_image)
        if foto and len(foto[0]) <= 500:
            kuota.regjistro_thirrje(kur)
            if _foto_eshte_e_paster(foto[1], konfig):
                artikulli.foto_jashtme = foto[0]
                artikulli.save(update_fields=["foto_jashtme"])
                stat["riparuar"] += 1
                continue
        artikulli.eshte_publikuar = False
        artikulli.save(update_fields=["eshte_publikuar"])
        stat["hequr"] += 1


def _ora(dt):
    return dt.astimezone(kuota.TIRANE).strftime("%H:%M") if dt else "-"


ARSYET = ("pa_foto", "foto_refuzuar", "shkurter", "refuzuar", "gabim", "pa_buxhet")


def _stat_bosh():
    return dict.fromkeys(("publikuar", "riparuar", "hequr") + ARSYET, 0)


def _rreshti_i_logut(stat, plan, model):
    """Një rresht i qartë për çdo ekzekutim (Render -> Logs, kërko 'Autopilot')."""
    rreshti = (
        f"Autopilot: publikuar={stat['publikuar']} kaluar={sum(stat[a] for a in ARSYET)} "
        f"({' '.join(f'{a}={stat[a]}' for a in ARSYET)}) "
        f"gemini_sot={plan.thirrje_sot}/{plan.limiti} kuota_mbetur={plan.mbetur} "
        f"kete_ore={plan.thirrje_ore}/{plan.kufiri_ores} model={model}"
    )
    if stat["riparuar"] or stat["hequr"]:
        rreshti += f" | foto e shtuar={stat['riparuar']} hequr pa foto={stat['hequr']}"
    if plan.bllokuar_deri:
        rreshti += f" | kuota e mbaruar, pritet deri {_ora(plan.bllokuar_deri)}"
    elif not plan.ne_dritare:
        rreshti += " | jashtë orarit 07-23 (vetëm lajme urgjente)"
    return rreshti


def _blloko_nga_429(e, kur):
    deri, limit_ditor, lloji = kuota.analizo_429(e.teksti, kur)
    kuota.blloko(deri, limit_ditor, kur)
    logger.warning(
        "Autopilot: kuota %s e Gemini u arrit%s, pritet deri %s",
        lloji, f" (limiti ditor {limit_ditor})" if limit_ditor else "", _ora(deri),
    )


MAX_VERSIONE = 2  # sa versione (media) të një lajmi provohen për foto/tekst


def ekzekuto_autopilotin(kur=None):
    """Një ekzekutim i plotë. Kthen numrin e artikujve të publikuar."""
    from .models import Kategoria

    konfig = _konfig()
    if not konfig["aktiv"] or not konfig["api_key"]:
        logger.warning("Autopilot joaktiv: mungon GEMINI_API_KEY ose AUTOPILOT=0")
        return 0

    kategorite_db = {k.emri: k for k in Kategoria.objects.all()}
    if not kategorite_db:
        return 0

    kur = kur or kuota.tani()
    stat = _stat_bosh()
    plan = kuota.plani(kur)
    if plan.bllokuar_deri or (plan.normale == 0 and plan.urgjente == 0):
        # Nuk ka buxhet: as RSS nuk lexohet, as Gemini nuk thirret
        logger.info(_rreshti_i_logut(stat, plan, konfig["model"]))
        return 0

    try:
        _riparo_fotot(konfig, kur, stat)
    except GeminiLimit as e:
        _blloko_nga_429(e, kur)
        logger.info(_rreshti_i_logut(stat, kuota.plani(kur), konfig["model"]))
        return 0

    te_gjitha = _merr_nga_rss()
    kandidatet = _zgjidh_lajmet(te_gjitha, kur)

    normale = kuota.per_kete_ekzekutim(plan)  # lajme sipas kufirit të orës
    # Lajmet urgjente mund të marrin edhe pak nga rezerva (edhe jashtë orarit)
    shtese = min(kuota.URGJENTE_PER_EKZEKUTIM, max(0, plan.urgjente - normale))
    for grupi in kandidatet:
        if normale <= 0 and shtese <= 0:
            break
        if normale <= 0 and not grupi["urgjent"]:
            stat["pa_buxhet"] += 1
            continue

        # Versioni i parë që ka tekst dhe foto të madhe (pa thirrur Gemini)
        for lajm in grupi["anetaret"][:MAX_VERSIONE]:
            gati = _pergatit(lajm, te_gjitha)
            if not isinstance(gati, str):
                break
        if isinstance(gati, str):
            stat[gati] += 1
            continue

        kuota.regjistro_thirrje(kur)  # Google e numëron edhe nëse dështon
        if normale > 0:
            normale -= 1
        else:
            shtese -= 1
        try:
            rezultati = _publiko(lajm, konfig, kategorite_db, *gati)
        except GeminiLimit as e:
            _blloko_nga_429(e, kur)
            break
        except Exception as e:
            stat["gabim"] += 1
            logger.warning("Autopilot dështoi për %s: %s", lajm["linku"], e)
            continue
        if isinstance(rezultati, str):
            stat[rezultati] += 1
        else:
            stat["publikuar"] += 1

    logger.info(_rreshti_i_logut(stat, kuota.plani(kur), konfig["model"]))
    return stat["publikuar"]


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
    plan = kuota.plani()
    if plan.bllokuar_deri:
        # Kuota e mbaruar: Gemini nuk thirret deri në rivendosje (09:00 Tiranë)
        logger.info(_rreshti_i_logut(_stat_bosh(), plan, konfig["model"]))
        return f"ok (kuota e mbaruar, pritet deri {_ora(plan.bllokuar_deri)})"
    koha_fundit = cache.get(KOHA_KEY)
    if koha_fundit and time.time() - koha_fundit < MIN_SEKONDA:
        return "ok (u ekzekutua së fundmi)"
    if not cache.add(LOCK_KEY, 1, 5 * 60):
        return "ok (po punon)"
    cache.set(KOHA_KEY, time.time(), 24 * 60 * 60)
    threading.Thread(target=_ne_sfond, daemon=True).start()
    return "ok (u nis)"


def gjej_dublikatat(artikujt, lajmet_rss=()):
    """
    Grupet e artikujve të autopilotit që janë i njëjti lajm (nga media të ndryshme).
    Krahason tekstin origjinal nga RSS kur është ende aty, përndryshe tekstin e rishkruar.
    Kthen [(artikulli_qe_mbetet, [dublikatat])]; mbetet ai me foto, me më shumë lexime, më i hershmi.
    """
    from django.utils.html import strip_tags

    nga_linku = {l["linku"]: _shenjat_e_lajmit(l) for l in lajmet_rss}
    te_dhena = []
    for a in artikujt:
        rishkruar = _shenjat_e_lajmit({"titulli": a.titulli, "teksti": strip_tags(a.permbajtja)})
        te_dhena.append((a, rishkruar, nga_linku.get(a.burimi_url)))
    krahasuesi = _Krahasuesi(
        [s[1] for s in nga_linku.values()] + [s[1] for _, s, _ in te_dhena]
    )

    def i_njejti(x, y):
        if x[2] and y[2] and krahasuesi.i_njejti(x[2], y[2]):
            return True
        return krahasuesi.i_njejti(x[1], y[1])

    grupet = []
    for x in sorted(te_dhena, key=lambda x: x[0].pk):
        for g in grupet:
            if i_njejti(x, g[0]):
                g.append(x)
                break
        else:
            grupet.append([x])

    rezultati = []
    for g in grupet:
        if len(g) < 2:
            continue
        artikujt_e_grupit = sorted(
            (x[0] for x in g), key=lambda a: (not a.foto_url, -a.shikime, a.pk)
        )
        rezultati.append((artikujt_e_grupit[0], artikujt_e_grupit[1:]))
    return rezultati
