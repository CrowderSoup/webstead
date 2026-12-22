import re

from .models import UserAgentBotRule, UserAgentFalsePositive, Visit


MAX_USER_AGENT_LENGTH = 512


def validate_bot_pattern(pattern: str) -> None:
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(str(exc)) from exc


def evaluate_user_agent_against_pattern(pattern: str, user_agent: str) -> bool:
    if not pattern or not user_agent:
        return False
    return bool(re.search(pattern, user_agent[:MAX_USER_AGENT_LENGTH]))


def should_flag_user_agent(user_agent: str):
    if not user_agent:
        return False, None
    rule = UserAgentBotRule.get_current()
    if not rule.enabled or not rule.pattern:
        return False, None
    if UserAgentFalsePositive.objects.filter(user_agent=user_agent).exists():
        return False, None
    try:
        matched = evaluate_user_agent_against_pattern(rule.pattern, user_agent)
    except re.error:
        # The form validates patterns, but a bad stored one must not lose visits.
        return False, None
    if not matched:
        return False, None
    return True, rule.version


def mark_false_positive(user_agent: str) -> bool:
    """Exempt a user agent from the bot rule and unflag its visits. Returns True if newly marked."""
    _, created = UserAgentFalsePositive.objects.get_or_create(user_agent=user_agent)
    Visit.objects.filter(user_agent=user_agent).update(
        is_suspected_bot=False,
        suspected_bot_pattern_version=None,
    )
    return created


def unmark_false_positive(user_agent: str) -> bool:
    """Drop the exemption and re-flag the user agent's visits if the rule matches. Returns True if it was marked."""
    deleted, _ = UserAgentFalsePositive.objects.filter(user_agent=user_agent).delete()
    if not deleted:
        return False
    flagged, version = should_flag_user_agent(user_agent)
    if flagged:
        Visit.objects.filter(user_agent=user_agent).update(
            is_suspected_bot=True,
            suspected_bot_pattern_version=version,
        )
    return True
