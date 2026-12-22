"""Thin wrapper around Mastodon.py."""

from mastodon import Mastodon  # installed Mastodon.py library

from .models import MastodonAccount


def get_client(account: MastodonAccount) -> Mastodon:
    """Return an authenticated Mastodon client for the given account."""
    return Mastodon(
        client_id=account.app.client_id,
        client_secret=account.app.client_secret,
        access_token=account.access_token,
        api_base_url=account.app.instance_url,
    )
