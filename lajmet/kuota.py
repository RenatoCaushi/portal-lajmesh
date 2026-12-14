"""
Buxheti ditor i Gemini (plani falas) për autopilotin.

- Google e rivendos kuotën ditore (RPD) në mesnatë sipas orës së Paqësorit,
  pra në 09:00 (ose 08:00 kur ndryshon ora verore) sipas orës së Tiranës.
- Buxheti shpërndahet në orët 07:00-23:00 të Tiranës, që lajmet të dalin gjatë
  gjithë ditës dhe jo të gjitha në orën e parë.
- Një pjesë e vogël (REZERVA) mbetet për lajmet e rëndësishme (vrasje, atentat...),
  që mund të publikohen edhe kur kufiri i orës ka mbaruar.
- Kur Google kthen 429, autopiloti nuk e thërret më deri në rivendosje.

Konfigurimi (Render -> Environment), të gjitha opsionale:
  GEMINI_RPD          limiti ditor i projektit; nëse mungon, përdoret ai që
                      Google tregon në gabimin 429, përndryshe LIMITI_PARAZGJEDHUR
  AUTOPILOT_MAX_ORE   maksimumi i thirrjeve në orë (parazgjedhja: 10)
"""
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from django.db.models import F

TIRANE = ZoneInfo("Europe/Tirane")
PAQESOR = ZoneInfo("America/Los_Angeles")

ORA_FILLIMIT = 7          # 07:00 Tiranë
ORA_MBARIMIT = 23         # 23:00 Tiranë (ora 23 nuk përfshihet)
LIMITI_PARAZGJEDHUR = 500  # Flash-Lite falas (raportuar nga zhvilluesit); mësohet nga 429
SIGURIA = 0.05            # pjesë e limitit që nuk përdoret kurrë (gabime numërimi)
REZERVA = 0.10            # pjesë e limitit vetëm për lajmet urgjente
EKZEKUTIME_ORE = 4        # cron-job.org thërret çdo 15 minuta
URGJENTE_PER_EKZEKUTIM = 1  # lajme urgjente mbi kufirin e orës, për ekzekutim


@dataclass
class Plani:
    normale: int          # thirrje të lejuara tani për lajme të zakonshme
    urgjente: int         # thirrje të lejuara tani për lajme urgjente (përfshin rezervën)
    thirrje_sot: int
    limiti: int
    kufiri_ores: int      # sa thirrje lejohen në këtë orë
    thirrje_ore: int
    bllokuar_deri: datetime | None
    ne_dritare: bool      # a jemi në 07:00-23:00

    @property
    def mbetur(self):
        return max(0, self.limiti - self.thirrje_sot)


def tani():
    return datetime.now(TIRANE)


def dita_kuotes(kur):
    return kur.astimezone(PAQESOR).date()


def rivendosja_e_ardhshme(kur):
    """Mesnata e ardhshme sipas orës së Paqësorit (kur Google rivendos kuotën)."""
    ne_paqesor = kur.astimezone(PAQESOR)
    neser = (ne_paqesor + timedelta(days=1)).date()
    return datetime(neser.year, neser.month, neser.day, tzinfo=PAQESOR)


def ne_dritare(kur):
    return ORA_FILLIMIT <= kur.astimezone(TIRANE).hour < ORA_MBARIMIT


def oret_e_mbetura(kur):
    """Sa orë publikimi (07-23 Tiranë) kanë mbetur deri në rivendosjen e kuotës, përfshirë këtë."""
    fundi = rivendosja_e_ardhshme(kur)
    ora = kur.astimezone(TIRANE).replace(minute=0, second=0, microsecond=0)
    numri = 0
    while ora < fundi:
        if ne_dritare(ora):
            numri += 1
        # +1 orë në UTC, që ndërrimi i orës verore të mos e prishë numërimin
        ora = (ora.astimezone(timezone.utc) + timedelta(hours=1)).astimezone(TIRANE)
    return numri


def _max_ore():
    return int(os.environ.get("AUTOPILOT_MAX_ORE", "10") or 10)


def limiti():
    """GEMINI_RPD > limiti i mësuar nga Google > parazgjedhja."""
    from .models import AutopilotKuota

    nga_env = os.environ.get("GEMINI_RPD", "").strip()
    if nga_env.isdigit() and int(nga_env) > 0:
        return int(nga_env)
    mesuar = (
        AutopilotKuota.objects.filter(limiti_mesuar__isnull=False)
        .order_by("-dita").values_list("limiti_mesuar", flat=True).first()
    )
    return mesuar if mesuar is not None else LIMITI_PARAZGJEDHUR


def _gjendja(kur):
    from .models import AutopilotKuota

    gjendja, _ = AutopilotKuota.objects.get_or_create(dita=dita_kuotes(kur))
    ora = kur.astimezone(TIRANE).replace(minute=0, second=0, microsecond=0)
    if gjendja.ora != ora:
        gjendja.ora, gjendja.thirrje_ore = ora, 0
        gjendja.save(update_fields=["ora", "thirrje_ore"])
    return gjendja


def plani(kur=None):
    kur = kur or tani()
    g = _gjendja(kur)
    lim = limiti()
    bllokuar = g.bllokuar_deri if g.bllokuar_deri and g.bllokuar_deri > kur else None

    siguria = math.ceil(lim * SIGURIA)
    rezerva = math.ceil(lim * REZERVA)
    normale_mbetur = max(0, lim - siguria - rezerva - g.thirrje)
    oret = oret_e_mbetura(kur)
    dritare = ne_dritare(kur)

    kufiri_ores = 0
    if normale_mbetur and oret:
        kufiri_ores = min(_max_ore(), max(1, normale_mbetur // oret))

    normale = max(0, kufiri_ores - g.thirrje_ore) if dritare else 0
    normale = min(normale, normale_mbetur)
    urgjente = max(0, lim - siguria - g.thirrje)
    if bllokuar:
        normale = urgjente = 0

    return Plani(
        normale=normale, urgjente=urgjente, thirrje_sot=g.thirrje, limiti=lim,
        kufiri_ores=kufiri_ores, thirrje_ore=g.thirrje_ore,
        bllokuar_deri=bllokuar, ne_dritare=dritare,
    )


def per_kete_ekzekutim(plan):
    """Thirrjet normale për këtë ekzekutim: kufiri i orës ndahet në 4 ekzekutime (çdo 15 min)."""
    return min(plan.normale, max(1, math.ceil(plan.kufiri_ores / EKZEKUTIME_ORE))) if plan.normale else 0


def regjistro_thirrje(kur=None):
    """Thirret PARA çdo thirrjeje në Gemini (Google e numëron edhe kur dështon)."""
    from .models import AutopilotKuota

    kur = kur or tani()
    g = _gjendja(kur)
    AutopilotKuota.objects.filter(pk=g.pk).update(
        thirrje=F("thirrje") + 1, thirrje_ore=F("thirrje_ore") + 1
    )


def analizo_429(teksti, kur=None):
    """
    Lexon gabimin 429 të Google. Kthen (bllokuar_deri, limiti_ditor_ose_None, lloji).
    - kuota ditore  -> pritet deri në rivendosje, dhe mësohet limiti real
    - kuota e minutës -> pritet sa thotë Google (retryDelay), ose 1 minutë
    - e panjohur    -> pritet 15 minuta
    """
    kur = kur or tani()
    try:
        detajet = json.loads(teksti).get("error", {}).get("details", [])
    except (ValueError, AttributeError):
        detajet = []

    ditore = minute = False
    limit_ditor = None
    pritje = None
    for d in detajet:
        lloji = d.get("@type", "")
        if lloji.endswith("QuotaFailure"):
            for v in d.get("violations", []):
                qid = v.get("quotaId", "") + v.get("quotaMetric", "")
                if "PerDay" in qid:
                    ditore = True
                    vlera = str(v.get("quotaValue", ""))
                    if vlera.isdigit():
                        limit_ditor = int(vlera)
                elif "PerMinute" in qid:
                    minute = True
        elif lloji.endswith("RetryInfo"):
            m = re.match(r"([\d.]+)s", str(d.get("retryDelay", "")))
            if m:
                pritje = float(m.group(1))

    if ditore:
        return rivendosja_e_ardhshme(kur), limit_ditor, "ditore"
    if minute:
        return kur + timedelta(seconds=max(30, pritje or 60)), None, "minute"
    return kur + timedelta(minutes=15), None, "e panjohur"


def blloko(deri, limit_ditor=None, kur=None):
    from .models import AutopilotKuota

    kur = kur or tani()
    g = _gjendja(kur)
    fushat = {"bllokuar_deri": deri}
    if limit_ditor:
        fushat["limiti_mesuar"] = limit_ditor
        # Google e ka numëruar: limiti është arritur
        fushat["thirrje"] = max(g.thirrje, limit_ditor)
    AutopilotKuota.objects.filter(pk=g.pk).update(**fushat)
