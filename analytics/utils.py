import requests

def get_client_ip(request):
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")

GEOLOCATION_TIMEOUT_SECONDS = 2


def geolocate_ip(ip):
    """Country/region/city from ipapi.co; empty when the service can't answer."""
    if not ip:
        return {}
    try:
        r = requests.get(f"https://ipapi.co/{ip}/json/", timeout=GEOLOCATION_TIMEOUT_SECONDS)
        data = r.json()
    except (requests.RequestException, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "country": data.get("country_code") or "",
        "region": data.get("region") or "",
        "city": data.get("city") or "",
    }
