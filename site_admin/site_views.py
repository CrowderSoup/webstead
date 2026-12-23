"""Site: who you are, how it looks and what shows where, on one page.

Text and choices are one form with one Save. Menus, redirects and the theme save
as you go, each through a small form of its own.
"""

from django.contrib import messages
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Max, Q
from django.forms import inlineformset_factory
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from analytics.numbers import destinations, missing_pages
from core.models import HCard, HCardEmail, HCardPhoto, HCardUrl, Menu, MenuItem, Redirect, SiteConfiguration
from files.models import File

from .forms import HCardEmailForm, HCardForm, HCardUrlForm, MenuItemForm, RedirectForm, SiteConfigurationForm
from .responses import done, failed
from .theme_views import live_theme
from .views import _staff_guard

UrlFormSet = inlineformset_factory(HCard, HCardUrl, form=HCardUrlForm, extra=1)
EmailFormSet = inlineformset_factory(HCard, HCardEmail, form=HCardEmailForm, extra=1)
MENUS = {"main_menu": "Top", "footer_menu": "Footer"}
FORM_ID = "site-form"


@require_http_methods(["GET", "POST"])
def site_settings(request):
    guard = _staff_guard(request)
    if guard:
        return guard

    card = HCard.objects.filter(user=request.user).order_by("pk").first() or HCard(user=request.user)
    data = (request.POST, request.FILES) if request.method == "POST" else ()
    site = SiteConfigurationForm(*data, instance=SiteConfiguration.get_solo())
    you = HCardForm(*data, instance=card)
    urls = UrlFormSet(*data, instance=card, prefix="urls")
    emails = EmailFormSet(*data, instance=card, prefix="emails")
    forms = [site, you, urls, emails]
    if request.method == "POST" and all([form.is_valid() for form in forms]):
        with transaction.atomic():
            site.save()
            if card.pk or any(form.has_changed() for form in (you, urls, emails)):
                if not card.uid:
                    card.uid = request.build_absolute_uri("/")
                for form in (you, urls, emails):
                    form.save()
                _save_photos(card, request)
        messages.success(request, "Saved.")
        return redirect("site_admin:site_settings")

    # The page has forms of its own between these fields, so each names the one it is in.
    for form in (site, you, *urls, *emails):
        for field in form.fields.values():
            field.widget.attrs["form"] = FORM_ID
    config = SiteConfiguration.get_solo()
    return render(
        request,
        "site_admin/site/index.html",
        {
            "site": site,
            "you": you,
            "urls": urls,
            "emails": emails,
            "has_errors": request.method == "POST",
            "photos": card.photos.all() if card.pk else [],
            "FORM_ID": FORM_ID,
            "menus": [
                {"key": key, "label": label, "menu": menu, "items": menu.menuitem_set.order_by("weight", "pk") if menu else []}
                for key, label in MENUS.items()
                for menu in [getattr(config, key)]
            ],
            "other_menus": Menu.objects.exclude(pk__in=[config.main_menu_id or 0, config.footer_menu_id or 0]),
            "destinations": destinations(),
            "theme": live_theme(),
            "missing": missing_pages(),
        },
    )


def _save_photos(card, request):
    """Add and drop photos. The files stay in Media. The first photo is the main one."""
    card.photos.filter(pk__in=[pk for pk in request.POST.getlist("photo_remove") if pk.isdigit()]).delete()
    for upload in request.FILES.getlist("photos"):
        if (upload.content_type or "").startswith("image/"):
            asset = File.objects.create(kind=File.IMAGE, file=upload, owner=request.user)
            HCardPhoto.objects.create(hcard=card, asset=asset, value=asset.file.url, sort_order=1000)
    main = request.POST.get("photo_main", "")
    photos = sorted(card.photos.all(), key=lambda photo: str(photo.pk) != main)
    for number, photo in enumerate(photos):
        photo.sort_order = number
    HCardPhoto.objects.bulk_update(photos, ["sort_order"])


# Menus


def _menu_answer(request, text, **extra):
    return done(request, text, to="site_admin:site_settings", **extra)


def _first_error(form):
    return next(iter(form.errors.values()))[0]


@require_POST
def menu_add(request, place):
    """Add a link to the top menu or the footer, or put a removed one back."""
    guard = _staff_guard(request)
    if guard:
        return guard

    if place not in MENUS:
        return failed(request, "There is no such menu.", to="site_admin:site_settings")
    config = SiteConfiguration.get_solo()
    menu = getattr(config, place) or Menu(title="Main" if place == "main_menu" else "Footer")
    form = MenuItemForm(request.POST, instance=MenuItem(menu=menu))
    if not form.is_valid():
        return failed(request, _first_error(form), to="site_admin:site_settings")
    if not menu.pk:
        menu.save()
        setattr(config, place, menu)
        config.save(update_fields=[place])
    weight = request.POST.get("weight", "")
    if weight.lstrip("-").isdigit():
        form.instance.weight = int(weight)
    else:
        last = menu.menuitem_set.aggregate(last=Max("weight"))["last"]
        form.instance.weight = 0 if last is None else last + 1
    form.instance.menu = menu
    item = form.save()
    return _menu_answer(request, f"{item.text} is in the menu.")


@require_POST
def menu_item_edit(request, item_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    form = MenuItemForm(request.POST, instance=get_object_or_404(MenuItem, pk=item_id))
    if not form.is_valid():
        return failed(request, _first_error(form), to="site_admin:site_settings")
    return _menu_answer(request, f"Saved {form.save().text}.")


@require_POST
def menu_item_remove(request, item_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    item = get_object_or_404(MenuItem, pk=item_id)
    config = SiteConfiguration.get_solo()
    place = next((key for key in MENUS if getattr(config, f"{key}_id") == item.menu_id), None)
    item.delete()
    fields = {"text": item.text, "url": item.url, "weight": item.weight}
    undo = (reverse("site_admin:menu_add", args=[place]), fields) if place else None
    return _menu_answer(request, f"{item.text} is out of the menu.", undo=undo)


@require_POST
def menu_order(request, menu_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    items = {str(item.pk): item for item in get_object_or_404(Menu, pk=menu_id).menuitem_set.all()}
    ids = [pk for pk in request.POST.get("order", "").split(",") if pk in items]
    # One added meanwhile isn't in the list; it goes last.
    for number, pk in enumerate([*ids, *(pk for pk in items if pk not in ids)]):
        items[pk].weight = number
    MenuItem.objects.bulk_update(items.values(), ["weight"])
    return _menu_answer(request, "Order saved.")


@require_POST
def menu_use(request, menu_id):
    """Swap in, or delete, a menu that isn't on the site."""
    guard = _staff_guard(request)
    if guard:
        return guard

    menu = get_object_or_404(Menu, pk=menu_id)
    action = request.POST.get("action")
    config = SiteConfiguration.get_solo()
    if action in MENUS:
        setattr(config, action, menu)
        config.save(update_fields=[action])
        return _menu_answer(request, f"{menu.title} is on your site now.")
    if action == "delete" and menu.pk not in (config.main_menu_id, config.footer_menu_id):
        menu.delete()
        return _menu_answer(request, f"Deleted {menu.title}.")
    return failed(request, "That menu is on your site, so it was kept.", to="site_admin:site_settings")


# Redirects


@require_http_methods(["GET", "POST"])
def redirect_list(request, redirect_id=None):
    """Every redirect. A POST adds one, or saves the one that is open."""
    guard = _staff_guard(request)
    if guard:
        return guard

    current = get_object_or_404(Redirect, pk=redirect_id) if redirect_id else None
    start = {"from_path": request.GET.get("from", ""), "redirect_type": Redirect.PERMANENTLY}
    form = RedirectForm(request.POST or None, instance=current, initial=None if current else start)
    if request.method == "POST":
        if form.is_valid():
            saved = form.save()
            undo = None if current else (reverse("site_admin:redirect_delete", args=[saved.pk]), {})
            return done(request, f"{saved.from_path} now goes to {saved.to_path}.", undo=undo, to="site_admin:redirect_list")
        if "application/json" in request.headers.get("Accept", ""):
            return failed(request, _first_error(form))
    query = request.GET.get("q", "").strip()
    redirects = Redirect.objects.order_by("from_path", "pk")
    if query:
        redirects = redirects.filter(Q(from_path__icontains=query) | Q(to_path__icontains=query))
    return render(
        request,
        "site_admin/site/redirects.html",
        {
            "page": Paginator(redirects, 50).get_page(request.GET.get("page")),
            "query": query,
            "form": form,
            "current": current,
            "missing": missing_pages(limit=20),
            "destinations": destinations(),
        },
    )


@require_POST
def redirect_delete(request, redirect_id):
    guard = _staff_guard(request)
    if guard:
        return guard

    gone = get_object_or_404(Redirect, pk=redirect_id)
    gone.delete()
    fields = {"from_path": gone.from_path, "to_path": gone.to_path, "redirect_type": gone.redirect_type}
    return done(
        request, f"{gone.from_path} doesn't go anywhere now.",
        undo=(reverse("site_admin:redirect_list"), fields), to="site_admin:redirect_list",
    )
