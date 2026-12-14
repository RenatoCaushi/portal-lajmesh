"""
Gjen artikujt e autopilotit që janë i njëjti lajm nga media të ndryshme dhe mban
vetëm një (atë me foto / me më shumë lexime / më të hershmin).

    python manage.py fshi_dublikatat            # vetëm tregon
    python manage.py fshi_dublikatat --fshi     # i fshin
"""
from datetime import datetime

from django.core.management.base import BaseCommand

from lajmet import kuota
from lajmet import lajme_automatike as auto
from lajmet.models import Artikull


class Command(BaseCommand):
    help = "Fshin dublikatat e sotme të autopilotit (i njëjti lajm nga media të ndryshme)."

    def add_arguments(self, parser):
        parser.add_argument("--fshi", action="store_true", help="fshiji (pa këtë vetëm tregon)")

    def handle(self, *args, **opts):
        sot = kuota.tani().replace(hour=0, minute=0, second=0, microsecond=0)
        artikujt = list(
            Artikull.objects.filter(burimi_url__isnull=False, data_publikimit__gte=sot)
        )
        grupet = auto.gjej_dublikatat(artikujt, auto._merr_nga_rss())
        if not grupet:
            self.stdout.write("Asnjë dublikatë sot.")
        for mbetet, dublikatat in grupet:
            self.stdout.write(f"MBETET  #{mbetet.pk} [{mbetet.burimi_emri}] {mbetet.titulli}")
            for d in dublikatat:
                self.stdout.write(f"  FSHIHET #{d.pk} [{d.burimi_emri}] {d.titulli}")
                if opts["fshi"]:
                    d.delete()
        if grupet and not opts["fshi"]:
            self.stdout.write("(vetëm tregim; shto --fshi për t'i fshirë)")
