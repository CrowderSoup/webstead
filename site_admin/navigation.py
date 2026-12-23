"""Where everything in the admin lives.

The sidebar, the phone tab bar, the tabs on each page and the command palette all
read ``PLACES``. A new screen needs one entry here.
"""

from dataclasses import dataclass

from django.urls import reverse

from core.models import SiteConfiguration
from goals.models import Goal
from projects.models import Project


@dataclass(frozen=True)
class Tab:
    label: str
    url_name: str
    # Other URL names that belong to this tab, such as its edit page.
    also: tuple = ()
    # Reached from the place's first page instead of a tab.
    inner: bool = False

    @property
    def url(self):
        return reverse(f"site_admin:{self.url_name}")

    def owns(self, url_name):
        return url_name == self.url_name or url_name in self.also


@dataclass(frozen=True)
class Place:
    key: str
    label: str
    tabs: tuple
    below_line: bool = False

    @property
    def url(self):
        return self.tabs[0].url

    @property
    def shown_tabs(self):
        return [tab for tab in self.tabs if not tab.inner]

    @property
    def icon(self):
        return f"site_admin/icons/{self.key}.svg"

    def owns(self, url_name):
        return any(tab.owns(url_name) for tab in self.tabs)


PLACES = (
    Place("today", "Today", (Tab("Today", "dashboard"),)),
    Place("inbox", "Inbox", (Tab("Inbox", "inbox"),)),
    Place(
        "content",
        "Content",
        (
            Tab(
                "Posts",
                "post_list",
                ("post_create", "post_edit", "post_history", "post_go_back", "post_trash", "post_permanent_delete", "post_bulk_action"),
            ),
            Tab("Pages", "page_list", ("page_create", "page_edit", "page_delete")),
            Tab("Media", "file_list", ("file_create", "file_edit", "file_delete")),
            Tab("Trash", "trash_list"),
        ),
    ),
    Place("projects", "Projects", (Tab("Projects", "project_list", ("project_create", "project_edit", "project_from_repo")),)),
    Place("goals", "Goals", (Tab("Goals", "goal_list", ("goal_create", "goal_edit")),)),
    Place(
        "numbers",
        "Numbers",
        (
            Tab("Numbers", "numbers"),
            Tab("Bots", "bot_list", inner=True),
        ),
    ),
    Place(
        "connections",
        "Connections",
        (
            Tab("Connections", "connections"),
            Tab("Webmentions", "webmention_list", inner=True),
            Tab("Apps and agents", "app_list", ("app_create", "app_edit"), inner=True),
            Tab("Mastodon", "mastodon_settings", inner=True),
            Tab("Strava", "strava_settings", ("strava_import",), inner=True),
            Tab("What agents did", "agent_log", inner=True),
            Tab("Failed requests", "request_log", inner=True),
        ),
        below_line=True,
    ),
    Place(
        "site",
        "Site",
        (
            Tab("Site", "site_settings"),
            Tab("Themes", "theme_settings", inner=True),
            Tab("Redirects", "redirect_list", ("redirect_edit",), inner=True),
            Tab("Sections", "section_list", inner=True),
        ),
        below_line=True,
    ),
)


@dataclass(frozen=True)
class Section:
    """A place that not every site needs. It shows once it is used or turned on."""

    key: str
    label: str
    pitch: str
    model: type

    @property
    def place(self):
        return next(place for place in PLACES if place.key == self.key)

    def in_use(self):
        return self.model.objects.exists()


SECTIONS = (
    Section(
        "projects",
        "Projects",
        "Give each thing you make its own page, with a logo, a status and the posts you write about it. "
        "Code projects can also show their commits and releases.",
        Project,
    ),
    Section(
        "goals",
        "Goals",
        "Track what you want to get done this year, such as books read or pictures posted. "
        "Some goals count themselves from your posts.",
        Goal,
    ),
)


def sections(config=None):
    """Every optional section with whether it shows. A choice made by hand wins over use."""
    chosen = (config or SiteConfiguration.get_solo()).admin_sections
    return [
        {"section": section, "on": chosen[section.key] if section.key in chosen else section.in_use()}
        for section in SECTIONS
    ]


def navigation(url_name=""):
    """The places to show, which one ``url_name`` is in, and the sections still to discover."""
    config = SiteConfiguration.get_solo()
    hidden = [entry["section"] for entry in sections(config) if not entry["on"]]
    hidden_keys = {section.key for section in hidden}
    current = next((place for place in PLACES if place.owns(url_name)), None)
    # A hidden section still shows while someone is in it, so they aren't lost.
    places = [place for place in PLACES if place.key not in hidden_keys or place is current]
    tab = next((tab for tab in current.tabs if tab.owns(url_name)), None) if current else None
    return {"places": places, "current": current, "tab": tab, "hidden": hidden}


def destinations(nav):
    """What the command palette offers before anyone types."""
    found = [
        {"label": "New post", "url": reverse("site_admin:post_create"), "hint": "write"},
        *(
            [{"label": "Add a project", "url": reverse("site_admin:project_from_repo"), "hint": "write"}]
            if any(place.key == "projects" for place in nav["places"])
            else []
        ),
        {"label": "New page", "url": reverse("site_admin:page_create"), "hint": "write"},
        {"label": "Upload a file", "url": reverse("site_admin:file_list"), "hint": "write"},
    ]
    site = reverse("site_admin:site_settings")
    for place in nav["places"]:
        found.append({"label": place.label, "url": place.url, "hint": "go"})
        found += [{"label": tab.label, "url": tab.url, "hint": place.label} for tab in place.tabs[1:]]
    found += [
        {"label": label, "url": f"{site}#{part}", "hint": "Site"}
        for label, part in (
            ("Your profile", "you"), ("Menus", "menus"), ("What shows where", "feeds"),
            ("Comment settings", "comments"), ("robots.txt", "advanced"),
        )
    ]
    found += [
        {"label": section.label, "url": reverse("site_admin:section_list"), "hint": "turn on"}
        for section in nav["hidden"]
    ]
    found.append({"label": "View site", "url": reverse("index"), "hint": "go"})
    return found
