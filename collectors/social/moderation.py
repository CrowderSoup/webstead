"""Moderating responses. The admin and the MCP tools both go through here."""
from django.conf import settings

from blog.comments import AkismetError, submit_ham, submit_spam
from blog.models import Comment

from .models import SocialResponse
from .responses import akismet_payload

ACTIONS = {
    "approve": Comment.APPROVED,
    "reject": Comment.REJECTED,
    "spam": Comment.SPAM,
    "delete": Comment.DELETED,
}


def moderate(response, action) -> tuple[bool, str]:
    """Returns whether anything changed, and "notified", "failed" or "" for
    what Akismet was told. Raises InvalidTransition for a deleted response."""
    if not response.transition_to(ACTIONS[action]):
        return False, ""
    submit = {"approve": submit_ham, "spam": submit_spam}.get(action)
    if not submit or response.kind != SocialResponse.REPLY or not response.author or not settings.AKISMET_API_KEY:
        return True, ""
    try:
        submit(
            akismet_payload(
                response.post,
                author=response.author.name,
                url=response.author.url,
                content=response.content,
                date=response.published_on,
            )
        )
    except AkismetError:
        return True, "failed"
    return True, "notified"
