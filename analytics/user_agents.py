from typing import Any, Optional

import requests

API_URL = "https://api.apicagent.com"
REQUEST_TIMEOUT_SECONDS = 2


def fetch_user_agent_details(user_agent: str) -> Optional[dict[str, Any]]:
    """Parsed details from the external UA API, or None when it can't answer."""
    if not user_agent:
        return None
    try:
        response = requests.get(
            API_URL,
            params={"ua": user_agent},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        return None
    return data if isinstance(data, dict) else None
