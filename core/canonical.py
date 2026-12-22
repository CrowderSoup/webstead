from django.conf import settings


def build_canonical_url(post) -> str:
    """Return the absolute URL for a post using the site's domain from SiteConfiguration."""
    try:
        from core.models import SiteConfiguration
        site = SiteConfiguration.get_solo()
        domain = (
            getattr(site, "site_url", None)
            or getattr(site, "domain", None)
            or getattr(site, "base_url", None)
            or getattr(settings, "MICROSUB_BASE_URL", "")
        )
        if domain:
            domain = domain.rstrip("/")
            if not domain.startswith(("http://", "https://")):
                domain = f"https://{domain}"
            return f"{domain}{post.get_absolute_url()}"
    except Exception:
        pass
    return post.get_absolute_url()
