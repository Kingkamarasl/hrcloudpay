import hashlib
from datetime import timedelta
from django.contrib.auth import get_user_model
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from .models import SecuritySession
from django.utils import timezone
User = get_user_model()

# last_seen_at is an observability field (the "Sessions" list), not an
# authorisation one: expiry is enforced by expires_at alone. Writing it on
# every authenticated request turned each API call into an UPDATE; this
# bounds that to at most one write per window per session.
LAST_SEEN_WRITE_INTERVAL = timedelta(minutes=1)


def _touch_last_seen(session, now):
    """Refresh ``last_seen_at`` at most once per LAST_SEEN_WRITE_INTERVAL.

    The WHERE clause carries the freshness check into the UPDATE itself, so
    two concurrent requests for the same session cannot both write it, and a
    steady-state request costs zero queries.
    """
    cutoff = now - LAST_SEEN_WRITE_INTERVAL
    # A conditional expression UPDATE rather than .save(): it carries the
    # freshness check into the WHERE clause, so concurrent requests for the
    # same session cannot both write, and a steady-state request costs zero
    # queries.
    #
    # str(session.pk) is deliberate: filter literals are rendered by the SQL
    # compiler without consulting the field's get_db_prep_value(), and SQLite
    # stores UUIDField values as undashed strings while Django renders a
    # hyphenated UUID parameter - so `pk=<uuid>` matches zero rows there and
    # silently defeats the debounce (a full write per request). Passing the
    # canonical undashed form matches on SQLite and Postgres alike.
    updated = SecuritySession.objects.filter(
        pk=str(session.pk), last_seen_at__lte=cutoff).update(last_seen_at=now)
    if updated:
        session.last_seen_at = now


class SecurityCookieAuthentication(BaseAuthentication):
    keyword = 'hrcloudpay_session'
    def authenticate(self, request):
        raw = request.COOKIES.get(self.keyword)
        if not raw: return None
        now = timezone.now()
        session = SecuritySession.objects.select_related('user','company').filter(secret_hash=hashlib.sha256(raw.encode()).hexdigest(), revoked_at__isnull=True, expires_at__gt=now).first()
        if not session or not session.user.is_active: return None
        _touch_last_seen(session, now)
        return (session.user, session)
