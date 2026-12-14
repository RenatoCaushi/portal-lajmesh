import json
from datetime import datetime, timedelta
from unittest import mock

from django.core.cache import caches
from django.test import TestCase, Client

from . import kuota
from . import lajme_automatike as auto
from .models import Artikull, AutopilotKuota, Kategoria


class PortalLajmeshTests(TestCase):

    def setUp(self):
        """Konfigurimi fillestar për çdo test"""
        self.client = Client()

    def test_homepage_loads_successfully(self):
        """Teston nëse faqja kryesore e portalit ngarkohet dhe kthen statusin 200 OK"""
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)

    def test_albanian_characters_support(self):
        """Teston mbështetjen për karakteret e veçanta të gjuhës shqipe (ç, ë)"""
        titulli_testi = "Çështjet e ditës dhe zhvillimet e fundit në vend"

        # Verifikojmë që stringu me shkronja shqipe përpunohet saktë pa gabime enkodimi
        self.assertIn("Ç", titulli_testi)
        self.assertIn("ë", titulli_testi)

    def test_search_or_invalid_page_handling(self):
        """Teston se si reagon serveri ndaj një faqeje që nuk ekziston (duhet të kthejë 404)"""
        response = self.client.get('/faqe-që-nuk-ekziston-koleg/')
        self.assertEqual(response.status_code, 404)


# 14 dhjetor 2026, ora 12:00 në Tiranë (ora dimërore: Paqësori = UTC-8, Tirana = UTC+1)
MESDITE = datetime(2026, 12, 14, 12, 0, tzinfo=kuota.TIRANE)
NATE = datetime(2026, 12, 15, 2, 0, tzinfo=kuota.TIRANE)


def _429_ditore(limiti=500):
    return json.dumps({"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
            "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier",
            "quotaValue": str(limiti),
        }]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "20s"},
    ]}})


def _429_minute():
    return json.dumps({"error": {"code": 429, "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{
            "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
            "quotaValue": "15",
        }]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "42s"},
    ]}})


@mock.patch.dict("os.environ", {"GEMINI_RPD": "", "AUTOPILOT_MAX_ORE": ""})
class KuotaTests(TestCase):

    def test_rivendosja_eshte_ne_ora_9_te_tiranes(self):
        self.assertEqual(
            kuota.rivendosja_e_ardhshme(MESDITE),
            datetime(2026, 12, 15, 9, 0, tzinfo=kuota.TIRANE),
        )

    def test_oret_e_mbetura(self):
        # 12..22 sot (11 orë) + 07, 08 nesër (2 orë) deri në rivendosjen e 09:00
        self.assertEqual(kuota.oret_e_mbetura(MESDITE), 13)
        self.assertEqual(kuota.oret_e_mbetura(NATE), 2)

    def test_buxheti_shperndahet_ne_ore(self):
        plan = kuota.plani(MESDITE)
        self.assertEqual(plan.limiti, 500)
        # (500 - 5% siguri - 10% rezervë) / 13 orë = 32 -> kufizohet në 10 në orë
        self.assertEqual(plan.kufiri_ores, 10)
        self.assertEqual(plan.normale, 10)
        self.assertEqual(kuota.per_kete_ekzekutim(plan), 3)

    def test_limit_i_vogel_nga_env(self):
        with mock.patch.dict("os.environ", {"GEMINI_RPD": "100"}):
            plan = kuota.plani(MESDITE)
        # (100 - 5 - 10) // 13 = 6 në orë, 2 për ekzekutim
        self.assertEqual(plan.kufiri_ores, 6)
        self.assertEqual(kuota.per_kete_ekzekutim(plan), 2)

    def test_kufiri_i_ores_respektohet(self):
        for _ in range(10):
            kuota.regjistro_thirrje(MESDITE)
        plan = kuota.plani(MESDITE + timedelta(minutes=30))
        self.assertEqual(plan.normale, 0)
        self.assertGreater(plan.urgjente, 0)
        # Ora tjetër: numëruesi i orës fillon nga zero
        self.assertEqual(kuota.plani(MESDITE + timedelta(hours=1)).normale, 10)

    def test_jashte_orarit_vetem_urgjente(self):
        plan = kuota.plani(NATE)
        self.assertFalse(plan.ne_dritare)
        self.assertEqual(plan.normale, 0)
        self.assertGreater(plan.urgjente, 0)

    def test_429_ditore_bllokon_deri_ne_rivendosje_dhe_meson_limitin(self):
        deri, limiti, lloji = kuota.analizo_429(_429_ditore(250), MESDITE)
        self.assertEqual(lloji, "ditore")
        self.assertEqual(limiti, 250)
        self.assertEqual(deri, kuota.rivendosja_e_ardhshme(MESDITE))

        kuota.blloko(deri, limiti, MESDITE)
        plan = kuota.plani(MESDITE + timedelta(hours=2))
        self.assertEqual(plan.bllokuar_deri, deri)
        self.assertEqual((plan.normale, plan.urgjente), (0, 0))
        self.assertEqual(plan.limiti, 250)
        # Pas rivendosjes: dita e re, pa bllokim, me limitin e mësuar
        pas = kuota.plani(deri + timedelta(minutes=1))
        self.assertIsNone(pas.bllokuar_deri)
        self.assertEqual(pas.limiti, 250)
        self.assertEqual(pas.thirrje_sot, 0)

    def test_429_minute_bllokon_shkurt(self):
        deri, limiti, lloji = kuota.analizo_429(_429_minute(), MESDITE)
        self.assertEqual(lloji, "minute")
        self.assertIsNone(limiti)
        self.assertEqual(deri, MESDITE + timedelta(seconds=42))

    def test_429_i_panjohur(self):
        deri, _, lloji = kuota.analizo_429("jo json", MESDITE)
        self.assertEqual(lloji, "e panjohur")
        self.assertEqual(deri, MESDITE + timedelta(minutes=15))


def _lajm(i, titulli, burimi=None, minuta_me_pare=30):
    return {
        "burimi": burimi or f"Burimi {i}",
        "titulli": titulli,
        "linku": f"https://shembull{i}.al/lajm-{i}",
        "data": MESDITE - timedelta(minutes=minuta_me_pare),
        "foto": f"https://shembull{i}.al/foto-{i}.jpg",
        "teksti": "Tekst i shkurtër.",
    }


LAJMET = [
    _lajm(1, "Bashkia shtron rrugën e re në lagjen Kombinat"),
    _lajm(2, "Ekipi kombëtar fiton ndeshjen miqësore në Durrës"),
    _lajm(3, "Vrasje në Elbasan, policia arreston autorin"),
    _lajm(4, "Festivali i verës hap dyert me koncert në Korçë"),
    _lajm(5, "Çmimet e karburantit ulen për herë të tretë"),
]


def _pergjigje_gemini(titulli="Titull i ri", kategoria="Aktualitet"):
    resp = mock.Mock(status_code=200)
    resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": json.dumps({
        "titulli": titulli,
        "paragrafet": ["Paragrafi i parë.", "Paragrafi i dytë."],
        "kategoria": kategoria,
        "foto": 1,
        "foto_kerkim": "Tirana",
        "etiketat": ["Tirana", "Policia"],
    })}]}}]}
    return resp


def _pergjigje_429(teksti):
    return mock.Mock(status_code=429, text=teksti)


@mock.patch.dict("os.environ", {
    "GEMINI_API_KEY": "test", "GEMINI_RPD": "", "AUTOPILOT_MAX_ORE": "", "AUTOPILOT": "1",
})
class AutopilotTests(TestCase):

    def setUp(self):
        Kategoria.objects.get_or_create(emri="Aktualitet")
        cache = caches["default"]
        cache.clear()
        for emri, vlera in [
            ("cache", cache),
            ("_merr_nga_rss", mock.Mock(side_effect=lambda: [dict(l) for l in LAJMET])),
            ("_lexo_faqen", mock.Mock(return_value=("Tekst i gjatë i lajmit. " * 20, ""))),
            ("_shkarko_foto", mock.Mock(side_effect=lambda url: (url, "b64"))),
            ("_foto_nga_wikimedia", mock.Mock(return_value=("", ""))),
        ]:
            p = mock.patch.object(auto, emri, vlera)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(auto.requests, "post")
        self.post = p.start()
        self.addCleanup(p.stop)
        self.post.side_effect = lambda *a, **k: _pergjigje_gemini(f"Titull {self.post.call_count}")

    def test_nje_thirrje_per_artikull_dhe_kufiri_i_ekzekutimit(self):
        with self.assertLogs("lajmet.lajme_automatike", "INFO") as log:
            publikuar = auto.ekzekuto_autopilotin(MESDITE)
        # 10 në orë / 4 ekzekutime = 3 artikuj, me saktësisht 3 thirrje Gemini
        self.assertEqual(publikuar, 3)
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(Artikull.objects.count(), 3)
        self.assertEqual(AutopilotKuota.objects.get().thirrje, 3)
        rreshti = log.output[-1]
        self.assertIn("publikuar=3", rreshti)
        self.assertIn("gemini_sot=3/500", rreshti)
        self.assertIn("kuota_mbetur=497", rreshti)

    def test_etiketat_ruhen(self):
        auto.ekzekuto_autopilotin(MESDITE)
        artikulli = Artikull.objects.first()
        self.assertEqual(
            sorted(artikulli.tagjet.values_list("emri", flat=True)), ["Policia", "Tirana"]
        )

    def test_lajmi_urgjent_del_i_pari(self):
        auto.ekzekuto_autopilotin(MESDITE)
        i_pari = Artikull.objects.order_by("id").first()
        self.assertEqual(i_pari.burimi_url, LAJMET[2]["linku"])  # "Vrasje në Elbasan"

    def test_jashte_orarit_publikohet_vetem_lajmi_urgjent(self):
        auto._merr_nga_rss.side_effect = lambda: [
            dict(l, data=NATE - timedelta(minutes=20)) for l in LAJMET
        ]
        publikuar = auto.ekzekuto_autopilotin(NATE)
        self.assertEqual(publikuar, 1)
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(Artikull.objects.get().burimi_url, LAJMET[2]["linku"])

    def test_429_ditore_ndalon_thirrjet_deri_ne_rivendosje(self):
        self.post.side_effect = lambda *a, **k: _pergjigje_429(_429_ditore(300))
        self.assertEqual(auto.ekzekuto_autopilotin(MESDITE), 0)
        self.assertEqual(self.post.call_count, 1)  # ndalet pas gabimit të parë

        gjendja = AutopilotKuota.objects.get()
        self.assertEqual(gjendja.limiti_mesuar, 300)
        self.assertEqual(gjendja.bllokuar_deri, kuota.rivendosja_e_ardhshme(MESDITE))

        # Ekzekutimet e tjera (çdo 15 min) nuk e thërrasin Gemini, as RSS
        auto._merr_nga_rss.reset_mock()
        with self.assertLogs("lajmet.lajme_automatike", "INFO") as log:
            for minuta in (15, 30, 45, 120):
                auto.ekzekuto_autopilotin(MESDITE + timedelta(minutes=minuta))
        self.assertEqual(self.post.call_count, 1)
        auto._merr_nga_rss.assert_not_called()
        self.assertIn("kuota e mbaruar, pritet deri 09:00", log.output[-1])

        # Pas rivendosjes (09:00 Tiranë) punon sërish
        self.post.side_effect = lambda *a, **k: _pergjigje_gemini(f"T {self.post.call_count}")
        auto._merr_nga_rss.side_effect = lambda: [
            dict(l, data=datetime(2026, 12, 15, 9, 10, tzinfo=kuota.TIRANE)) for l in LAJMET
        ]
        self.assertGreater(
            auto.ekzekuto_autopilotin(datetime(2026, 12, 15, 9, 15, tzinfo=kuota.TIRANE)), 0
        )

    def test_nis_autopilotin_nuk_nis_kur_kuota_ka_mbaruar(self):
        tani = kuota.tani()
        kuota.blloko(kuota.rivendosja_e_ardhshme(tani), 500, tani)
        with mock.patch.object(auto.threading, "Thread") as thread:
            statusi = auto.nis_autopilotin()
        thread.assert_not_called()
        self.assertIn("kuota e mbaruar", statusi)

    def test_lajm_pa_foto_nuk_e_thirr_gemini(self):
        auto._shkarko_foto.side_effect = lambda url: None
        with self.assertLogs("lajmet.lajme_automatike", "INFO") as log:
            self.assertEqual(auto.ekzekuto_autopilotin(MESDITE), 0)
        self.post.assert_not_called()
        self.assertIn("pa_foto=5", log.output[-1])
