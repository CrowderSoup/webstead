"""Where everything in the admin lives.

The sidebar, the phone tab bar, the tabs on each page and the command palette all
read ``PLACES``. A new screen needs one entry here.
"""

from dataclasses import dataclass, replace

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
    # Only for people who turned on developer tools; the page redirects otherwise.
    developer: bool = False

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
    def icon(self):
        return f"site_admin/icons/{self.key}.svg"

    def owns(self, url_name):
        return any(tab.owns(url_name) for tab in self.tabs)


PLACES = (
    Place("today", "Today", (Tab("Today", "dashboard"),)),
    Place(
        "inbox",
        "Inbox",
        (
            Tab(
                "To review",
                "interactions",
                ("interaction_bulk_action", "social_response_detail", "social_response_moderate"),
            ),
            Tab(
                "Comments",
                "comment_list",
                ("comment_detail", "comment_approve", "comment_mark_spam", "comment_delete"),
            ),
            Tab(
                "Webmentions",
                "webmention_list",
                (
                    "webmention_create",
                    "webmention_detail",
                    "webmention_resend",
                    "webmention_approve",
                    "webmention_reject",
                    "webmention_delete",
                ),
            ),
        ),
    ),
    Place(
        "content",
        "Content",
        (
            Tab(
                "Posts",
                "post_list",
                ("post_create", "post_edit", "post_delete", "post_permanent_delete", "post_bulk_action"),
            ),
            Tab("Pages", "page_list", ("page_create", "page_edit", "page_delete")),
            Tab("Media", "file_list", ("file_create", "file_edit", "file_delete")),
        ),
    ),
    Place("projects", "Projects", (Tab("Projects", "project_list", ("project_create", "project_edit")),)),
    Place("goals", "Goals", (Tab("Goals", "goal_list", ("goal_create", "goal_edit")),)),
    Place(
        "numbers",
        "Numbers",
        (
            Tab("Overview", "analytics_dashboard"),
            Tab("User agents", "analytics_user_agents"),
            Tab("Bot detection", "analytics_bot_detection"),
            Tab("Ignored agents", "analytics_ignored_user_agents"),
            Tab("Failed requests", "analytics_errors_by_user_agent"),
        ),
    ),
    Place(
        "connections",
        "Connections",
        (
            Tab("Collectors", "collector_list"),
            Tab("Mastodon", "mastodon_settings"),
            Tab("Strava", "strava_settings", ("strava_import",)),
            Tab(
                "Apps",
                "indieauth_settings",
                ("indieauth_client_create", "indieauth_client_detail", "indieauth_client_edit"),
            ),
            Tab("Agent activity", "mcp_activity_list", ("mcp_activity_detail",)),
            Tab(
                "Errors",
                "error_log_list",
                (
                    "error_log_detail",
                    "micropub_error_list",
                    "micropub_error_detail",
                    "indieauth_error_list",
                    "indieauth_error_detail",
                ),
                developer=True,
            ),
        ),
        below_line=True,
    ),
    Place(
        "site",
        "Site",
        (
            Tab("Settings", "site_settings"),
            Tab("You", "profile_edit"),
            Tab("Theme", "theme_settings"),
            Tab("Menus", "menu_list", ("menu_create", "menu_edit")),
            Tab("Redirects", "redirect_list", ("redirect_create", "redirect_edit")),
            Tab("Sections", "section_list"),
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
    places = [
        replace(place, tabs=tuple(tab for tab in place.tabs if config.developer_tools_enabled or not tab.developer))
        for place in PLACES
    ]
    current = next((place for place in places if place.owns(url_name)), None)
    # A hidden section still shows while someone is in it, so they aren't lost.
    places = [place for place in places if place.key not in hidden_keys or place is current]
    tab = next((tab for tab in current.tabs if tab.owns(url_name)), None) if current else None
    return {"places": places, "current": current, "tab": tab, "hidden": hidden}


def destinations(nav):
    """What the command palette offers before anyone types."""
    found = [
        {"label": "New post", "url": reverse("site_admin:post_create"), "hint": "write"},
        {"label": "New page", "url": reverse("site_admin:page_create"), "hint": "write"},
        {"label": "Upload a file", "url": reverse("site_admin:file_create"), "hint": "write"},
    ]
    for place in nav["places"]:
        found.append({"label": place.label, "url": place.url, "hint": "go"})
        found += [{"label": tab.label, "url": tab.url, "hint": place.label} for tab in place.tabs[1:]]
    found += [
        {"label": section.label, "url": reverse("site_admin:section_list"), "hint": "turn on"}
        for section in nav["hidden"]
    ]
    found.append({"label": "View site", "url": reverse("index"), "hint": "go"})
    return found
