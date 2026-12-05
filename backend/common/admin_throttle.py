"""Rate limit for the Django admin login form (password guessing)."""

from functools import wraps

from django.core.cache import cache
from django.http import HttpResponse

MAX_FAILED = 10
WINDOW_SECONDS = 15 * 60


def _client_ip(request) -> str:
    # Caddy overwrites X-Forwarded-For with the real client address.
    fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return fwd.split(",")[0].strip() or request.META.get("REMOTE_ADDR", "unknown")


def throttle_admin_login(login_view):
    @wraps(login_view)
    def wrapper(request, *args, **kwargs):
        if request.method != "POST":
            return login_view(request, *args, **kwargs)
        key = f"admin-login-fail:{_client_ip(request)}"
        if cache.get(key, 0) >= MAX_FAILED:
            return HttpResponse(
                "Too many failed login attempts. Try again in 15 minutes.",
                status=429,
                content_type="text/plain",
            )
        response = login_view(request, *args, **kwargs)
        if response.status_code == 302:  # logged in
            cache.delete(key)
        else:
            cache.add(key, 0, WINDOW_SECONDS)
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, 1, WINDOW_SECONDS)
        return response

    return wrapper
