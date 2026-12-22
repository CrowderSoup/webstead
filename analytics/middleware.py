import logging
import time

from django.utils.deprecation import MiddlewareMixin

from .models import EXCLUDED_PATH_PREFIXES
from .tasks import record_visit
from .utils import get_client_ip

logger = logging.getLogger(__name__)


class AnalyticsMiddleware(MiddlewareMixin):
    def process_request(self, request):
        if request.path.startswith(EXCLUDED_PATH_PREFIXES):
            return
        request._analytics_start_ts = time.time()

    def process_response(self, request, response):
        if request.path.startswith(EXCLUDED_PATH_PREFIXES):
            return response
        # Views opt out per request, e.g. post preview links.
        if getattr(request, "_skip_analytics", False):
            return response

        # The page it leads to is the visit. Redirects can also come from a
        # middleware that runs before there is a session or a user.
        if 300 <= response.status_code < 400:
            return response

        started_ts = getattr(request, "_analytics_start_ts", None)
        if started_ts is None:
            return response

        duration = int(time.time() - started_ts)

        user = getattr(request, "user", None)
        try:
            session_key = getattr(request, "session", None) and request.session.session_key
            if session_key is None and hasattr(request, "session"):
                request.session.save()
                session_key = request.session.session_key

            record_visit.delay(
                session_key=session_key,
                user_id=user.id if user and user.is_authenticated else None,
                ip=get_client_ip(request),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
                path=request.path,
                referrer=request.META.get("HTTP_REFERER", ""),
                duration=duration,
                response_status_code=response.status_code,
            )
        except Exception:
            # Fail open: a session store or broker outage must not fail the page being served.
            logger.exception("Could not queue visit for %s", request.path)

        return response
