import hmac
import os
from datetime import timedelta

from django.shortcuts import render, get_object_or_404, redirect
from django.db.models import Q, F
from django.core.paginator import Paginator
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from django.contrib.auth import login, logout
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone
from .models import Artikull, Kategoria, Koment, Reklama, Tag
from .youtube import merr_videot_e_fundit
from .lajme_automatike import nis_autopilotin


LAJME_PER_FAQE = 6


def _faqosja(request, lajmet_list, per_faqe, kartat):
    """
    Faqja e kërkuar e lajmeve. Për "Shiko më shumë lajme" (?pjese=1) kthen direkt
    vetëm kartat (HttpResponse); përndryshe një dict për kontekstin e faqes.
    """
    paginator = Paginator(lajmet_list, per_faqe)
    lajmet = paginator.get_page(request.GET.get('page'))

    if request.GET.get('pjese'):
        pergjigja = render(request, kartat, {'lajmet': lajmet})
        pergjigja['X-Faqja-Tjeter'] = lajmet.next_page_number() if lajmet.has_next() else ''
        pergjigja['X-Robots-Tag'] = 'noindex'
        return pergjigja

    # Parametrat e tjerë (kategoria, kërkimi) ruhen në lidhjet e faqeve
    parametrat = request.GET.copy()
    parametrat.pop('page', None)
    parametrat.pop('pjese', None)
    baza_qs = parametrat.urlencode()
    return {
        'lajmet': lajmet,
        # 1 … 4 5 [6] 7 8 … 26
        'faqet': paginator.get_elided_page_range(lajmet.number, on_each_side=2, on_ends=1),
        'baza_qs': baza_qs + '&' if baza_qs else '',
    }


def faqja_kryesore(request):
    # Rregullon artikujt pa slug nese ka
    try:
        for art in Artikull.objects.filter(Q(slug__isnull=True) | Q(slug='')):
            art.save()
    except Exception:
        pass

    lajmet_list = Artikull.publikuar.all().order_by('-data_publikimit')

    kerko = request.GET.get('kerko')
    if kerko:
        lajmet_list = lajmet_list.filter(
            Q(titulli__icontains=kerko) | Q(permbajtja__icontains=kerko)
        )

    kategoria_id = request.GET.get('kategoria')
    if kategoria_id:
        lajmet_list = lajmet_list.filter(kategoria_id=kategoria_id)

    faqosja = _faqosja(request, lajmet_list, LAJME_PER_FAQE, 'lajmet/_kartat.html')
    if isinstance(faqosja, HttpResponse):
        return faqosja  # "Shiko më shumë lajme": vetëm kartat

    slider_lajmet = lajmet_list[:3] if not kategoria_id else []
    kategorite = Kategoria.objects.all()

    try:
        reklama = Reklama.objects.filter(is_active=True).last()
    except Exception:
        reklama = None

    # "Më të lexuarat": top 5 nga 7 ditët e fundit, sipas numrit të leximeve.
    # Nëse nuk ka asnjë të tillë, merr top 5 të të gjitha kohërave.
    # Shfaqen vetëm në faqen kryesore, pa kërkim dhe pa filtër kategorie.
    me_te_lexuarat = []
    if not kerko and not kategoria_id:
        para_7_ditesh = timezone.now() - timedelta(days=7)
        me_te_lexuarat = list(
            Artikull.publikuar.filter(
                data_publikimit__gte=para_7_ditesh,
                shikime__gt=0,
            ).order_by('-shikime', '-data_publikimit')[:5]
        )
        if not me_te_lexuarat:
            me_te_lexuarat = list(
                Artikull.publikuar.filter(shikime__gt=0)
                .order_by('-shikime', '-data_publikimit')[:5]
            )

    context = {
        **faqosja,
        'slider_lajmet': slider_lajmet,
        'kategorite': kategorite,
        'reklama': reklama,
        'kategoria_zgjedhur': kategoria_id,
        'youtube_videot': merr_videot_e_fundit(3),
        'me_te_lexuarat': me_te_lexuarat,
    }
    return render(request, 'lajmet/index.html', context)


def rifresko_lajmet_automatike(request):
    """
    Thirret çdo 10 minuta nga cron-job.org: nis autopilotin në sfond
    (publikon lajme të reja) dhe mban faqen zgjuar në Render.
    Kërkon ?token= që përputhet me SYNC_TOKEN (Render -> Environment).
    """
    # .strip(): Render mund ta ruajë vlerën me një rresht të ri në fund
    pritet = os.environ.get("SYNC_TOKEN", "").strip()
    marre = request.GET.get("token", "").strip()
    if not pritet or not hmac.compare_digest(marre.encode(), pritet.encode()):
        return HttpResponse("forbidden", status=403, content_type="text/plain")
    return HttpResponse(nis_autopilotin(), content_type="text/plain")


def detajet_e_lajmit(request, slug):
    # Artikujt e hequr nga publikimi i sheh vetëm stafi
    burimi = Artikull.objects if request.user.is_staff else Artikull.publikuar
    artikull = get_object_or_404(burimi, slug=slug)

    # Trajtimi i dërgimit të formularit të komenteve
    if request.method == 'POST':
        emri = request.POST.get('emri', '').strip()
        permbajtja = request.POST.get('permbajtja', '').strip()

        if permbajtja:
            Koment.objects.create(
                artikulli=artikull,
                emri=emri if emri else 'Anonim',
                permbajtja=permbajtja,
                is_approved=True  # Ruan komentin direkt si të miratuar
            )
            return redirect('detajet_e_lajmit', slug=artikull.slug)

    # Numëruesi i leximeve: rritet vetëm kur faqja hapet (GET),
    # dhe jo kur hyn stafi (admini), që të mos fryhen numrat.
    if request.method == 'GET' and not request.user.is_staff:
        Artikull.objects.filter(pk=artikull.pk).update(shikime=F('shikime') + 1)

    kategorite = Kategoria.objects.all()

    try:
        reklama = Reklama.objects.filter(is_active=True).last()
    except Exception:
        reklama = None

    # Kontrolli për Paywall:
    ka_akses = True
    if artikull.eshte_premium:
        if not request.user.is_authenticated:
            ka_akses = False

    context = {
        'artikull': artikull,
        'kategorite': kategorite,
        'reklama': reklama,
        'ka_akses': ka_akses,
    }
    return render(request, 'lajmet/detajet.html', context)


def lajmet_sipas_etiketes(request, slug):
    tag = get_object_or_404(Tag, slug=slug)
    lajmet_list = (
        Artikull.publikuar.filter(tagjet=tag)
        .select_related('foto_media', 'kategoria')
        .order_by('-data_publikimit')
    )

    faqosja = _faqosja(request, lajmet_list, 12, 'lajmet/_kartat_etiketa.html')
    if isinstance(faqosja, HttpResponse):
        return faqosja  # "Shiko më shumë lajme": vetëm kartat

    context = {
        **faqosja,
        'tag': tag,
        'kategorite': Kategoria.objects.all(),
    }
    return render(request, 'lajmet/etiketa.html', context)


def faqja_e_abonimit(request):
    kategorite = Kategoria.objects.all()
    context = {
        'kategorite': kategorite,
    }
    return render(request, 'lajmet/abonohu.html', context)


def regjistrohu(request):
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            return redirect('faqja_kryesore')
    else:
        form = UserCreationForm()

    kategorite = Kategoria.objects.all()
    context = {
        'form': form,
        'kategorite': kategorite,
    }
    return render(request, 'lajmet/regjistrohu.html', context)


def hyrje(request):
    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            return redirect('faqja_kryesore')
    else:
        form = AuthenticationForm()

    kategorite = Kategoria.objects.all()
    context = {
        'form': form,
        'kategorite': kategorite,
    }
    return render(request, 'lajmet/hyrje.html', context)


def dil(request):
    logout(request)
    return redirect('faqja_kryesore')


@staff_member_required
def fshi_komentin(request, koment_id):
    koment = get_object_or_404(Koment, id=koment_id)
    artikull_slug = koment.artikulli.slug
    koment.delete()
    return redirect('detajet_e_lajmit', slug=artikull_slug)


def sitemap_xml(request):
    xml = ['<?xml version="1.0" encoding="UTF-8"?>']
    xml.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">')

    # 1. Faqja kryesore
    xml.append('  <url>')
    xml.append(f'    <loc>{request.build_absolute_uri(reverse("faqja_kryesore"))}</loc>')
    xml.append('    <changefreq>daily</changefreq>')
    xml.append('    <priority>1.0</priority>')
    xml.append('  </url>')

    # 2. Faqet statike kryesore
    faqet_statike = ['abonohu', 'regjistrohu', 'hyr']
    for faqe in faqet_statike:
        try:
            url = request.build_absolute_uri(reverse(faqe))
            xml.append('  <url>')
            xml.append(f'    <loc>{url}</loc>')
            xml.append('    <changefreq>monthly</changefreq>')
            xml.append('    <priority>0.7</priority>')
            xml.append('  </url>')
        except Exception:
            pass

    # 3. Artikujt duke përdorur slug-un ekzistues
    try:
        artikujt = Artikull.publikuar.all().order_by('-data_publikimit')[:200]
        for art in artikujt:
            if art.slug:
                url = request.build_absolute_uri(reverse('detajet_e_lajmit', kwargs={'slug': art.slug}))
                xml.append('  <url>')
                xml.append(f'    <loc>{url}</loc>')
                xml.append('    <changefreq>never</changefreq>')
                xml.append('    <priority>0.6</priority>')
                xml.append('  </url>')
    except Exception:
        pass

    xml.append('</urlset>')

    return HttpResponse("\n".join(xml), content_type="application/xml")