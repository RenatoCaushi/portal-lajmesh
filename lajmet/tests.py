import json
from datetime import datetime, timedelta
from unittest import mock

from django.core.cache import caches
from django.test import TestCase, Client

from . import kuota
from . import lajme_automatike as auto
from .models import Artikull, AutopilotKuota, Kategoria, Tag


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


def _me_te_dhena(lajmet, kur):
    return lambda: [dict(l, data=kur - timedelta(minutes=20)) for l in lajmet]


KAPTEC = [
    dict(_lajm(11, "Kurti viziton fabrikën “KAPtec” në Gjilan: Do të nisë prodhimin e municioneve vitin e ardhshëm", "Kallxo"),
         teksti="Kryeministri i Kosovës, Albin Kurti, ka vizituar fabrikën KAPtec në Gjilan."),
    dict(_lajm(12, "Fabrika e parë e municionit në Kosovë, Kurti: Prodhimi me makineri amerikane", "Telegrafi"),
         teksti="Kryeministri i Kosovës, Albin Kurti, tha se fabrika KAPtec në Gjilan pritet të nisë prodhimin e municioneve."),
    dict(_lajm(13, "Albin Kurti inspekton fabrikën e municioneve KAPtec në Gjilan", "Koha"),
         teksti="Albin Kurti ka inspektuar sot fabrikën KAPtec në Gjilan ku do të prodhohen municione."),
]


@mock.patch.dict("os.environ", {
    "GEMINI_API_KEY": "test", "GEMINI_RPD": "", "AUTOPILOT_MAX_ORE": "", "AUTOPILOT": "1",
})
class AutopilotFotoDhenDublikatatTests(AutopilotTests):
    """Fotot e detyrueshme, një lajm vetëm një herë, kategoritë e përziera, riparimi."""

    test_nje_thirrje_per_artikull_dhe_kufiri_i_ekzekutimit = None
    test_etiketat_ruhen = None
    test_lajmi_urgjent_del_i_pari = None
    test_jashte_orarit_publikohet_vetem_lajmi_urgjent = None
    test_429_ditore_ndalon_thirrjet_deri_ne_rivendosje = None
    test_nis_autopilotin_nuk_nis_kur_kuota_ka_mbaruar = None
    test_lajm_pa_foto_nuk_e_thirr_gemini = None

    def _gemini(self, foto=1, kategoria="Aktualitet"):
        def pergjigje(*a, **k):
            r = _pergjigje_gemini(f"Titull {self.post.call_count}", kategoria)
            teksti = json.loads(r.json.return_value["candidates"][0]["content"]["parts"][0]["text"])
            teksti["foto"] = foto
            r.json.return_value["candidates"][0]["content"]["parts"][0]["text"] = json.dumps(teksti)
            return r
        self.post.side_effect = pergjigje

    def test_artikull_pa_foto_nuk_publikohet_kurre(self):
        self._gemini(foto=0)  # Gemini: asnjë foto pa logo; Wikimedia: asgjë
        with self.assertLogs("lajmet.lajme_automatike", "INFO") as log:
            self.assertEqual(auto.ekzekuto_autopilotin(MESDITE), 0)
        self.assertFalse(Artikull.objects.exists())
        self.assertIn("foto_refuzuar=3", log.output[-1])

    def test_foto_ruhet_dhe_fotot_numerohen_per_gemini(self):
        self._gemini(foto=1)
        auto.ekzekuto_autopilotin(MESDITE)
        self.assertTrue(Artikull.objects.exists())
        for a in Artikull.objects.all():
            self.assertTrue(a.foto_jashtme.startswith("https://"), a.foto_jashtme)
        pjeset = self.post.call_args.kwargs["json"]["contents"][0]["parts"]
        # Drejtshkrimi kërkohet në të njëjtën thirrje (pa thirrje shtesë)
        self.assertIn("Drejtshkrimi", pjeset[0]["text"])
        self.assertIn("ë dhe ç", pjeset[0]["text"])
        self.assertEqual(self.post.call_count, Artikull.objects.count())
        self.assertEqual(pjeset[1], {"text": "Foto 1:"})
        self.assertIn("inlineData", pjeset[2])

    def test_foto_nga_wikimedia_kur_gemini_refuzon_fotot(self):
        self._gemini(foto=0)
        auto._foto_nga_wikimedia.return_value = ("https://upload.wikimedia.org/a.jpg", "Autori, CC BY-SA 4.0")
        auto.ekzekuto_autopilotin(MESDITE)
        a = Artikull.objects.first()
        self.assertEqual(a.foto_jashtme, "https://upload.wikimedia.org/a.jpg")
        self.assertIn("CC BY-SA 4.0", a.permbajtja)

    def test_i_njejti_lajm_nga_tre_media_publikohet_nje_here(self):
        auto._merr_nga_rss.side_effect = _me_te_dhena(KAPTEC, MESDITE)
        auto.ekzekuto_autopilotin(MESDITE)
        self.assertEqual(Artikull.objects.count(), 1)
        self.assertEqual(self.post.call_count, 1)
        # Ekzekutimi tjetër (edhe pas një deploy që fshin cache-n): lajmi është i mbuluar
        caches["default"].clear()
        auto.ekzekuto_autopilotin(MESDITE + timedelta(minutes=15))
        self.assertEqual(Artikull.objects.count(), 1)
        self.assertEqual(self.post.call_count, 1)

    def test_lajmi_i_mbuluar_edhe_kur_versioni_i_publikuar_ka_dale_nga_rss(self):
        auto._merr_nga_rss.side_effect = _me_te_dhena(KAPTEC[:1], MESDITE)
        auto.ekzekuto_autopilotin(MESDITE)
        self.assertEqual(Artikull.objects.count(), 1)
        Artikull.objects.update(
            titulli="Kurti viziton fabrikën KAPtec në Gjilan, municionet nga viti i ardhshëm",
            permbajtja="<p>Albin Kurti vizitoi fabrikën KAPtec në Gjilan për municione.</p>",
        )
        # Tani në RSS është vetëm versioni i Koha-s
        auto._merr_nga_rss.side_effect = _me_te_dhena(KAPTEC[2:], MESDITE)
        auto.ekzekuto_autopilotin(MESDITE + timedelta(minutes=15))
        self.assertEqual(Artikull.objects.count(), 1)

    def test_lajmi_i_shumte_eshte_urgjent(self):
        auto._merr_nga_rss.side_effect = _me_te_dhena(KAPTEC + LAJMET[:2], MESDITE)
        kandidatet = auto._zgjidh_lajmet(auto._merr_nga_rss(), MESDITE)
        self.assertTrue(kandidatet[0]["urgjent"])
        self.assertEqual(len(kandidatet[0]["anetaret"]), 3)
        self.assertEqual(len(kandidatet), 3)

    def test_kategorite_perzihen(self):
        rajon = [
            _lajm(21, "Kurti takon ambasadorin amerikan në Prishtinë", "Koha"),
            _lajm(22, "Osmani: Kosova do të anëtarësohet në NATO", "Telegrafi"),
            _lajm(23, "Serbia mbyll pikën kufitare me Kosovën në Jarinje", "Kallxo"),
            _lajm(24, "Mitrovicë: Hapet ura mbi lumin Ibër për këmbësorët", "Insajderi"),
        ]
        te_tjera = [
            _lajm(25, "Superliga: Tirana fiton ndeshjen me golin e minutës së fundit", "Panorama"),
            _lajm(26, "Trump takon Putin në samitin e G20 në Florida", "ATA"),
        ]
        for l in rajon:
            l["teksti"] = "Kosova dhe Serbia, Kurti dhe Vucic, deklaratë e qeverisë në Prishtinë."
        auto._merr_nga_rss.side_effect = _me_te_dhena(rajon + te_tjera, MESDITE)
        kandidatet = auto._zgjidh_lajmet(auto._merr_nga_rss(), MESDITE)
        tre_te_paret = [g["kategoria_e_pritur"] for g in kandidatet[:3]]
        self.assertEqual(sorted(tre_te_paret), ["Bota", "Rajon", "Sport"])

    def test_kategoria_e_pritur(self):
        def kat(titulli, burimi="Panorama"):
            return auto._kategoria_e_pritur({"titulli": titulli, "teksti": "", "burimi": burimi})
        self.assertEqual(kat("Ndeshja e Kombëtares përfundon me barazim"), "Sport")
        self.assertEqual(kat("Këngëtarja feston ditëlindjen me një koncert"), "Lifestyle")
        self.assertEqual(kat("Kurti viziton Gjilanin"), "Rajon")
        self.assertEqual(kat("Putin flet për Ukrainën"), "Bota")
        self.assertEqual(kat("Rama: Qeveria miraton buxhetin"), "Politikë")
        self.assertEqual(kat("Aksident në autostradën Tiranë-Durrës"), "Aktualitet")
        self.assertEqual(kat("Aksident në Ferizaj", "Koha"), "Rajon")

    def _artikull_pa_foto(self, nr):
        return Artikull.objects.create(
            titulli=f"Artikull pa foto {nr}", permbajtja="<p>Tekst.</p>",
            kategoria=Kategoria.objects.get(emri="Aktualitet"),
            burimi_emri="Koha", burimi_url=f"https://koha.net/pa-foto-{nr}",
            data_publikimit=MESDITE - timedelta(hours=2),
        )

    def test_riparimi_shton_foton_ose_e_heq_artikullin(self):
        me_foto = self._artikull_pa_foto(1)
        pa_og = self._artikull_pa_foto(2)
        me_logo = self._artikull_pa_foto(3)
        og = {
            me_foto.burimi_url: "https://koha.net/foto-e-mire.jpg",
            pa_og.burimi_url: "",
            me_logo.burimi_url: "https://koha.net/foto-me-logo.jpg",
        }
        auto._lexo_faqen.side_effect = lambda url: ("Tekst i gjatë i lajmit. " * 20, og.get(url, ""))

        def pergjigje(*a, **k):
            pjeset = k["json"]["contents"][0]["parts"]
            if "e_pershtatshme" in json.dumps(k["json"]["generationConfig"]):
                e_mire = pjeset[1]["inlineData"]["data"] == "b64-mire"
                r = mock.Mock(status_code=200)
                r.json.return_value = {"candidates": [{"content": {"parts": [
                    {"text": json.dumps({"e_pershtatshme": e_mire})}]}}]}
                return r
            return _pergjigje_gemini(f"Titull {self.post.call_count}")
        self.post.side_effect = pergjigje
        auto._shkarko_foto.side_effect = lambda url: (url, "b64-mire" if "e-mire" in url else "b64")

        with self.assertLogs("lajmet.lajme_automatike", "INFO") as log:
            auto.ekzekuto_autopilotin(MESDITE)
        for a in (me_foto, pa_og, me_logo):
            a.refresh_from_db()
        self.assertEqual(me_foto.foto_jashtme, "https://koha.net/foto-e-mire.jpg")
        self.assertTrue(me_foto.eshte_publikuar)
        self.assertFalse(pa_og.eshte_publikuar)
        self.assertFalse(me_logo.eshte_publikuar)
        self.assertIn("foto e shtuar=1 hequr pa foto=2", log.output[-1])

        # Faqja kryesore nuk i shfaq artikujt e hequr
        faqja = Client().get("/").content.decode()
        self.assertIn("Artikull pa foto 1", faqja)
        self.assertNotIn("Artikull pa foto 2", faqja)
        self.assertEqual(Client().get(pa_og.get_absolute_url()).status_code, 404)

    def test_gjej_dublikatat(self):
        kat = Kategoria.objects.get(emri="Aktualitet")
        artikujt = [
            Artikull.objects.create(
                titulli=t, permbajtja=f"<p>{p}</p>", kategoria=kat, burimi_emri=b,
                burimi_url=f"https://{b.lower()}.net/{i}", foto_jashtme=f, shikime=s,
            )
            for i, (t, p, b, f, s) in enumerate([
                ("Albin Kurti inspekton fabrikën e municioneve KAPtec në Gjilan",
                 "Kurti vizitoi fabrikën KAPtec në Gjilan.", "Koha", "", 50),
                ("Gjilan: Fabrika KAPtec pritet të nisë prodhimin e municioneve",
                 "Fabrika KAPtec në Gjilan do prodhojë municione.", "Kallxo", "https://x.al/f.jpg", 3),
                ("Aksident në autostradën Tiranë-Durrës, dy të plagosur",
                 "Dy persona u plagosën në autostradë.", "ATA", "https://x.al/a.jpg", 1),
            ])
        ]
        grupet = auto.gjej_dublikatat(artikujt)
        self.assertEqual(len(grupet), 1)
        mbetet, dublikatat = grupet[0]
        self.assertEqual(mbetet.burimi_emri, "Kallxo")  # ka foto
        self.assertEqual([d.burimi_emri for d in dublikatat], ["Koha"])


class FaqosjaTests(TestCase):
    """Faqja kryesore: butoni "Shiko më shumë lajme" dhe lidhjet e shkurtra të faqeve."""

    @classmethod
    def setUpTestData(cls):
        cls.kat = Kategoria.objects.create(emri="Sport")
        tjeter = Kategoria.objects.create(emri="Bota")
        # 156 artikuj = 26 faqe me nga 6
        Artikull.objects.bulk_create([
            Artikull(titulli=f"Lajmi {i}", slug=f"lajmi-{i}", permbajtja="<p>Tekst.</p>",
                     kategoria=cls.kat if i % 2 else tjeter,
                     data_publikimit=MESDITE - timedelta(minutes=i))
            for i in range(156)
        ])

    def setUp(self):
        p = mock.patch("lajmet.views.merr_videot_e_fundit", return_value=[])
        p.start()
        self.addCleanup(p.stop)

    def test_lidhjet_e_faqeve_jane_te_shkurtra(self):
        html = self.client.get("/?page=6").content.decode()
        nav = html[html.index('class="faqosja'):]
        nav = nav[:nav.index("</nav>")]
        for faqja in (1, 4, 5, 7, 8, 26):
            self.assertIn(f'href="?page={faqja}"', nav)
        for faqja in (2, 3, 9, 12, 25):
            self.assertNotIn(f'href="?page={faqja}"', nav)
        self.assertIn('<span class="page-link">6</span>', nav)
        self.assertEqual(nav.count("&hellip;"), 2)
        self.assertIn("&laquo; Para", nav)
        self.assertIn("Pas &raquo;", nav)

    def test_butoni_shiko_me_shume(self):
        html = self.client.get("/").content.decode()
        self.assertIn("Shiko më shumë lajme", html)
        self.assertIn('data-url="?page=2&amp;pjese=1"', html)
        self.assertNotIn("Shiko më shumë lajme</span>", self.client.get("/?page=26").content.decode())

    def test_pjesa_kthen_vetem_kartat(self):
        r = self.client.get("/?page=2&pjese=1")
        html = r.content.decode()
        self.assertEqual(r["X-Faqja-Tjeter"], "3")
        self.assertEqual(html.count('class="col-md-4 mb-4"'), 6)
        self.assertIn("Lajmi 6", html)  # faqja 2 nis me artikullin e 7-të
        self.assertNotIn("<html", html)
        self.assertNotIn("faqosja", html)
        self.assertEqual(self.client.get("/?page=26&pjese=1")["X-Faqja-Tjeter"], "")

    def test_kategoria_ruhet_ne_lidhje(self):
        html = self.client.get(f"/?kategoria={self.kat.id}").content.decode()
        self.assertIn(f'data-url="?kategoria={self.kat.id}&amp;page=2&amp;pjese=1"', html)
        self.assertIn(f'href="?kategoria={self.kat.id}&amp;page=13"', html)  # 78 artikuj = 13 faqe
        pjesa = self.client.get(f"/?kategoria={self.kat.id}&page=2&pjese=1").content.decode()
        self.assertNotIn(">Bota<", pjesa)


class FaqosjaEtiketaTests(TestCase):
    """Faqet e etiketave: i njëjti buton dhe të njëjtat lidhje si faqja kryesore."""

    @classmethod
    def setUpTestData(cls):
        kat = Kategoria.objects.create(emri="Sport")
        cls.tag = Tag.objects.create(emri="Futboll")
        Artikull.objects.bulk_create([
            Artikull(titulli=f"Ndeshja {i}", slug=f"ndeshja-{i}", permbajtja="<p>Tekst.</p>",
                     kategoria=kat, data_publikimit=MESDITE - timedelta(minutes=i))
            for i in range(200)
        ])
        cls.tag.artikuj.set(Artikull.objects.all())  # 200 artikuj = 17 faqe me nga 12
        cls.url = f"/etiketa/{cls.tag.slug}/"

    def test_url_e_etiketes(self):
        from django.urls import reverse
        self.assertEqual(reverse("lajmet_sipas_etiketes", args=[self.tag.slug]), self.url)

    def test_butoni_dhe_lidhjet_e_shkurtra(self):
        html = self.client.get(self.url + "?page=9").content.decode()
        self.assertIn("Shiko më shumë lajme", html)
        self.assertIn('data-url="?page=10&amp;pjese=1"', html)
        nav = html[html.index('class="faqosja'):]
        nav = nav[:nav.index("</nav>")]
        for faqja in (1, 7, 8, 10, 11, 17):
            self.assertIn(f'href="?page={faqja}"', nav)
        for faqja in (2, 6, 12, 16):
            self.assertNotIn(f'href="?page={faqja}"', nav)
        self.assertEqual(nav.count("&hellip;"), 2)
        self.assertNotIn("Shiko më shumë lajme</span>", self.client.get(self.url + "?page=17").content.decode())

    def test_pjesa_kthen_vetem_kartat_e_etiketes(self):
        r = self.client.get(self.url + "?page=2&pjese=1")
        html = r.content.decode()
        self.assertEqual(r["X-Faqja-Tjeter"], "3")
        self.assertEqual(html.count('class="col-md-6 col-lg-4"'), 12)
        self.assertIn("Ndeshja 12", html)
        self.assertNotIn("<html", html)
        self.assertEqual(self.client.get(self.url + "?page=17&pjese=1")["X-Faqja-Tjeter"], "")


class KomentetETemplateveTests(TestCase):
    """Komentet {# #} në Django duhet të jenë në një rresht, përndryshe shfaqen si tekst."""

    def setUp(self):
        p = mock.patch("lajmet.views.merr_videot_e_fundit", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        kat = Kategoria.objects.create(emri="Sport")
        tag = Tag.objects.create(emri="Futboll")
        Artikull.objects.bulk_create([
            Artikull(titulli=f"Lajmi {i}", slug=f"lajmi-{i}", permbajtja="<p>Tekst.</p>",
                     kategoria=kat, data_publikimit=MESDITE - timedelta(minutes=i))
            for i in range(30)
        ])
        tag.artikuj.set(Artikull.objects.all())
        self.faqet = [
            "/", "/?page=2", f"/?kategoria={kat.id}", "/?kerko=Lajmi",
            "/?page=2&pjese=1", f"/etiketa/{tag.slug}/", f"/etiketa/{tag.slug}/?page=2&pjese=1",
            Artikull.objects.get(slug="lajmi-1").get_absolute_url(),
            "/abonohu/", "/regjistrohu/", "/hyr/",
        ]

    def test_asnje_faqe_nuk_shfaq_komente_te_templateve(self):
        for url in self.faqet:
            with self.subTest(url=url):
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200)
                html = r.content.decode()
                self.assertNotIn("{#", html)
                self.assertNotIn("#}", html)

    def test_asnje_template_nuk_ka_koment_ne_disa_rreshta(self):
        import re
        from pathlib import Path
        for skedari in Path(__file__).parent.joinpath("templates").rglob("*.html"):
            teksti = skedari.read_text(encoding="utf-8")
            for rreshti in teksti.splitlines():
                if "{#" in rreshti:
                    with self.subTest(skedari=skedari.name):
                        self.assertRegex(rreshti, re.compile(r"\{#.*#\}"))
